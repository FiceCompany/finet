"""Tests for worldwide discovery: transport modes, bootstrap, DHT and NAT.

Covers the parts that are easy to get subtly wrong and expensive to debug in
the field:

* the three discovery scopes must register exactly the right DHT keys — a
  node in "connections" mode must not leak into the global mesh, and one in
  "bootstrap" mode must be findable by the other users of that bootstrap;
* bootstrap status must reflect a real dial outcome, and the shared-user
  counter must ignore our own record;
* the port-mapping layer must fail gracefully on a network with no gateway
  rather than raising into startup;
* Fi.Connections membership must survive the gossip export limit, which is
  what previously left a freshly joined network empty.
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from finet.core.account import Account, update_mutable_profile  # noqa: E402
from finet.core.config import (  # noqa: E402
    DEFAULT_TRANSPORT_MODE,
    DHT_NETWORK_CUSTOM,
    DHT_NETWORK_MAINLINE,
    PROTOCOL_T2T,
    TRANSPORT_AUTO,
    TRANSPORT_BOOTSTRAP,
    TRANSPORT_CONNECTIONS,
    TRANSPORT_DHT,
    TRANSPORT_SERVER,
)
from finet.core.e2ee import public_key_b64  # noqa: E402
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network.dht import DHTStore  # noqa: E402
from finet.network.mainline_dht import (  # noqa: E402
    MainlineRendezvous,
    bdecode,
    bootstrap_infohash,
    bootstrap_key,
    mesh_infohash,
    nid_infohash,
    network_infohash,
    relay_infohash,
)
from finet.network.node import FinetNode  # noqa: E402
from finet.network.relay import (  # noqa: E402
    ROLE_DIRECT,
    ROLE_RELAYED,
    ROLE_UNKNOWN,
    classify_role,
    relay_candidates,
    relay_path_for,
)

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


def make_account(name: str, **kwargs) -> Account:
    seed, salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    # ``generate_identity_seed`` hands back raw bytes, but ``Account`` stores
    # both salts as hex — ``save_account`` does ``bytes.fromhex`` on them, and
    # ``json.dumps`` cannot serialize bytes at all.
    salt_hex = salt.hex()
    return Account(
        name=name, password_hash="x", password_salt=salt_hex, color="#ffffff",
        n_font="Verdana", m_font="Verdana", nid=generate_nid(seed),
        linklocal=generate_linklocal(seed), identity_salt=salt_hex,
        peer_pub=pub.hex(), peer_priv_enc=priv.hex(), snpid=generate_snpid(seed),
        ecdh_pub=public_key_b64(priv), **kwargs,
    )


def run(coro):
    return asyncio.run(coro)


_APP = None


def qt_app():
    """Return the one ``QApplication`` this process is allowed to have.

    Qt cannot reliably create a second ``QApplication`` after the first has
    been destroyed, and a locally-scoped one is destroyed the moment the test
    that created it returns.  That is exactly what happened here: the thread
    test's app was collected, the next widget test built a fresh one, and the
    process died inside ``SettingsTab`` with no traceback.  A module-level
    reference keeps the same instance alive for every test.
    """
    global _APP
    from PyQt6.QtWidgets import QApplication

    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    return _APP


# ---------------------------------------------------------------------------
def test_transport_scopes() -> None:
    """Each mode must announce exactly the DHT keys it is supposed to."""
    print("\n-- transport modes and DHT scopes --")
    check("three transport modes exist", {TRANSPORT_DHT, TRANSPORT_BOOTSTRAP, TRANSPORT_CONNECTIONS} == {
        "dht", "bootstrap", "connections"
    })
    check("default mode is the global DHT", DEFAULT_TRANSPORT_MODE == TRANSPORT_DHT)

    async def probe(mode: str, bootstrap: list, networks: list) -> dict:
        account = make_account(f"scope-{mode}", transport_mode=mode, bootstrap_peers=bootstrap)
        node = FinetNode(account, port=0)
        for net_id in networks:
            node.join_network(net_id, "n")
        # Skip the network I/O; only the registration decision is under test.
        node._running = True
        node._start_rendezvous()
        keys = set()
        if node._rendezvous:
            keys = set(node._rendezvous._registered.keys())
        node._running = False
        if node._rendezvous:
            node._rendezvous.stop()
        return keys

    async def main() -> None:
        bootstrap = ["tcp://bootstrap.example:9400"]
        net_id = "FNC-TESTSCOPE000001"

        dht_keys = await probe(TRANSPORT_DHT, [], [net_id])
        check("dht mode announces the global mesh", mesh_infohash() in dht_keys)
        check("dht mode announces its Fi.nID", any(
            k for k in dht_keys if k != mesh_infohash() and k != network_infohash(net_id)
        ))
        check("dht mode announces Fi.Connections networks", network_infohash(net_id) in dht_keys)

        conn_keys = await probe(TRANSPORT_CONNECTIONS, [], [net_id])
        check("connections mode announces the overlay", network_infohash(net_id) in conn_keys)
        check("connections mode stays out of the global mesh", mesh_infohash() not in conn_keys)

        boot_keys = await probe(TRANSPORT_BOOTSTRAP, bootstrap, [])
        fingerprint = bootstrap[0]
        check("bootstrap mode announces the bootstrap swarm",
              bootstrap_infohash(fingerprint) in boot_keys)
        check("bootstrap mode stays out of the global mesh", mesh_infohash() not in boot_keys)

    run(main())


def test_dht_network_selection() -> None:
    """The DHT network selector must drive the router list."""
    print("\n-- DHT network selection --")
    account = make_account("dhtnet", transport_mode=TRANSPORT_DHT)
    node = FinetNode(account, port=0)

    node.set_dht_network(DHT_NETWORK_MAINLINE)
    check("mainline uses the built-in routers", node._dht_routers() == [])

    custom = ["dht.example.net:6881", "10.0.0.5:6882"]
    node.set_dht_network(DHT_NETWORK_CUSTOM, custom)
    check("custom network uses the given routers", node._dht_routers() == custom)
    check("custom network is reported", node.network_status()["dht_network"] == DHT_NETWORK_CUSTOM)

    node.set_dht_network(DHT_NETWORK_MAINLINE)
    check("switching back clears the custom list", node._dht_routers() == [])

    parsed = MainlineRendezvous._parse_router("dht.example.net:6881")
    check("router parsing keeps the port", parsed == ("dht.example.net", 6881))
    check("router parsing defaults the port", MainlineRendezvous._parse_router("host.tld") == ("host.tld", 6881))
    check("router parsing strips a scheme",
          MainlineRendezvous._parse_router("udp://h.tld:1234") == ("h.tld", 1234))


def test_bootstrap_state() -> None:
    """Bootstrap status and the shared-user counter."""
    print("\n-- bootstrap status and user count --")
    account = make_account("bootnode", transport_mode=TRANSPORT_BOOTSTRAP,
                           bootstrap_peers=["tcp://127.0.0.1:9"])
    node = FinetNode(account, port=0)

    snapshot = node.bootstrap_status_snapshot()
    check("bootstrap mode is reported as enabled", snapshot["enabled"] is True)
    check("the configured address is listed", len(snapshot["addresses"]) == 1)
    check("an untried address starts idle", snapshot["addresses"][0]["state"] == "idle")

    # A dead address must be recorded as a failure, not silently swallowed.
    # The dial itself is bounded by a 5 s connect timeout, so give the probe
    # room to finish rather than asserting on a still-in-flight dial.
    async def dial_fail() -> None:
        node._running = True
        try:
            await asyncio.wait_for(node._probe_bootstrap("tcp://127.0.0.1:9"), timeout=12)
        except asyncio.TimeoutError:
            pass
        node._running = False

    run(dial_fail())
    entry = node.bootstrap_status_snapshot()["addresses"][0]
    check("an unreachable bootstrap is marked failed", entry["state"] == "failed",
          f"state={entry['state']} err={entry['error'][:30]}")
    check("the failure carries a reason the user can act on", bool(entry["error"]),
          f"err={entry['error'][:30]!r}")

    # A malformed address is rejected without touching the network at all.
    bad = make_account("badboot", transport_mode=TRANSPORT_BOOTSTRAP,
                       bootstrap_peers=["not-an-address"])
    bad_node = FinetNode(bad, port=0)
    run(bad_node._probe_bootstrap("not-an-address"))
    bad_entry = bad_node.bootstrap_status_snapshot()["addresses"][0]
    check("a malformed bootstrap address is marked invalid",
          bad_entry["state"] == "invalid", f"state={bad_entry['state']}")

    # A second node sharing the bootstrap must be counted, but never ourselves.
    other = make_account("peer")
    node.dht.put(bootstrap_key(node._bootstrap_fingerprint(), other.nid),
                 {"nid": other.nid, "peer_id": "pid", "profile": {}, "ts": 1.0})
    node.dht.put(bootstrap_key(node._bootstrap_fingerprint(), account.nid),
                 {"nid": account.nid, "peer_id": "self", "profile": {}, "ts": 1.0})
    check("shared bootstrap users are counted", node.bootstrap_users_count() == 1,
          f"count={node.bootstrap_users_count()}")
    check("our own record is excluded",
          node.bootstrap_status_snapshot()["users"] == 1)

    empty = FinetNode(make_account("noboot"), port=0)
    check("no bootstrap configured reports unconfigured",
          empty.bootstrap_status_snapshot()["state"] == "unconfigured")
    check("no bootstrap means zero users", empty.bootstrap_users_count() == 0)


def test_gossip_priority() -> None:
    """Overlay records must survive the gossip export limit.

    ``put`` stamps every record with ``time.time()`` and the export is
    freshest-first, so a record only risks being truncated when it is *older*
    than the flood around it.  The overlay records therefore go in first, then
    300 newer nID records — which is exactly the shape of a busy node that
    joined a network a while ago.
    """
    print("\n-- gossip export priority --")
    store = DHTStore()
    store.put("/finet/net/FNC-TEST/alice", {"peer_id": "alice", "ts": 1.0})
    store.put("/finet/bs/fp/bob", {"peer_id": "bob", "ts": 1.0})
    for index in range(300):
        store.put(f"/finet/nid/nid{index}", {"peer_id": f"p{index}", "ts": index})

    plain = store.dump_for_gossip(50)
    check("a plain export can miss the overlay record",
          not any(item["key"].startswith("/finet/net/") for item in plain))
    check("a plain export can miss the bootstrap record",
          not any(item["key"].startswith("/finet/bs/") for item in plain))

    prioritised = store.dump_for_gossip(50, ("/finet/net/", "/finet/bs/", "/finet/pub-srv/"))
    keys = [item["key"] for item in prioritised]
    check("prioritised export always carries the network record",
          "/finet/net/FNC-TEST/alice" in keys)
    check("prioritised export always carries the bootstrap record",
          "/finet/bs/fp/bob" in keys)
    check("the export still honours its limit", len(prioritised) == 50)
    check("the export is otherwise freshest-first",
          keys[2] == "/finet/nid/nid299", f"got {keys[2]}")


def test_connections_two_nodes() -> None:
    """Two nodes that join the same network must see each other as members.

    Both nodes are put in ``connections`` mode and their rendezvous is stopped
    so the test never touches the public DHT: a live Mainline lookup can hand a
    node an unrelated mesh peer, and waiting on "has any peer at all" then
    reads the member list before the gossip that populates it has arrived.
    Membership itself is asserted on, not connectivity.
    """
    print("\n-- Fi.Connections two-node membership --")

    async def main() -> None:
        alice = make_account("alice", transport_mode=TRANSPORT_CONNECTIONS)
        bob = make_account("bob", transport_mode=TRANSPORT_CONNECTIONS)
        node_a = FinetNode(alice, port=0)
        node_b = FinetNode(bob, port=0)
        await node_a.start()
        await node_b.start()
        try:
            for node in (node_a, node_b):
                if node._rendezvous:
                    node._rendezvous.stop()
                    node._rendezvous = None

            net = node_a.create_network("Overlay")
            net_id = net["id"]
            node_b.join_network(net_id, "Overlay")

            # The joiner dials the founder; membership then spreads through the
            # hello gossip in both directions.
            await node_b.dial("127.0.0.1", node_a.port)

            def members_of(node, network_id: str) -> list:
                networks = [n for n in node.list_networks() if n["id"] == network_id]
                return (networks[0].get("members") if networks else []) or []

            def members(node) -> list:
                return members_of(node, net_id)

            for _ in range(50):
                await asyncio.sleep(0.1)
                if len(members(node_a)) == 2 and len(members(node_b)) == 2:
                    break

            check("the two nodes connect", bool(node_a.peers and node_b.peers))

            for label, node in (("a", node_a), ("b", node_b)):
                networks = [n for n in node.list_networks() if n["id"] == net_id]
                listed = members(node)
                online = sum(1 for m in listed if m.get("online"))
                check(f"node {label} sees the network", bool(networks))
                check(f"node {label} sees both members", len(listed) == 2,
                      f"members={[m.get('name') for m in listed]}")
                check(f"node {label} sees both members online", online == 2, f"online={online}")
                check(f"node {label} marks the founder as owner",
                      any(m.get("owner") for m in listed))
                check(f"node {label} lists itself as online",
                      any(m["nid"] == node.account.nid and m["online"] for m in listed))

            # A network nobody joined must stay empty on both sides.
            stranger = node_a.create_network("Empty")
            check("an unjoined network has no other members",
                  len(members_of(node_a, stranger["id"])) == 1,
                  f"members={[m.get('name') for m in members_of(node_a, stranger['id'])]}")
            check("the two networks do not leak into each other",
                  len(members(node_b)) == 2)
        finally:
            await node_a.stop()
            await node_b.stop()

    run(main())


def test_rendezvous_registration() -> None:
    """Registering a key must schedule it immediately, not after the interval."""
    print("\n-- rendezvous scheduling and status --")
    rendezvous = MainlineRendezvous(on_peers=lambda peers, ih: None, interval=600.0)
    status = rendezvous.status()
    check("status reports a state", "state" in status)
    check("status starts with no keys", status["keys"] == 0)

    key = network_infohash("FNC-SCHEDULE0000001")
    rendezvous.register(key, 9400)
    check("registration is recorded", rendezvous.status()["keys"] == 1)
    check("a new key is due immediately", rendezvous._due.get(key) == 0.0)
    check("registration wakes the loop", rendezvous._wake.is_set())

    rendezvous.unregister(key)
    check("unregistration removes the key", rendezvous.status()["keys"] == 0)
    check("unregistration clears the schedule", key not in rendezvous._due)

    rendezvous.set_routers(["custom.example:6881"], "custom")
    check("custom routers are reported", rendezvous.status()["routers"] == ["custom.example:6881"])
    check("custom network is reported", rendezvous.status()["network"] == "custom")
    rendezvous.set_routers([], "mainline")
    check("falling back to mainline is reported", rendezvous.status()["network"] == "mainline")


def test_heartbeat_survives_a_failed_pass() -> None:
    """A single transient error must not kill the heartbeat.

    The heartbeat is what sends anything at all to our established peers.  It
    used to have unguarded statements (``dht.put_nid``, ``broadcast``, gossip),
    so one exception ended the task for good; every read loop then hit its 65 s
    idle timeout and dropped the peer.  That presents as "the user gets thrown
    off the server at a random moment" — one failure, then a wave of
    disconnects a minute later.
    """
    print("\n-- maintenance loops survive a failed pass --")
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "src/finet/network/node.py").read_text(
        encoding="utf-8"
    )
    loops = {
        "_heartbeat_loop": "65 s idle timeout drops every peer",
        "_reconnect_loop": "the node never reconnects again",
        "_bootstrap_loop": "bootstrap presence silently stops",
        "_mesh_expand_loop": "mesh expansion silently stops",
        "_read_loop": "the peer is dropped on one bad packet",
    }
    functions = {
        node.name: node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
    }

    def collect(stmts, in_try: bool, guarded: list, bare: list) -> None:
        for s in stmts:
            if isinstance(s, ast.Try):
                collect(s.body, True, guarded, bare)
                continue
            text = ast.unparse(s).split("\n")[0][:50]
            (guarded if in_try else bare).append(text)
            nested = getattr(s, "body", None)
            if isinstance(nested, list) and nested:
                collect(nested, in_try, guarded, bare)

    for name, symptom in loops.items():
        fn = functions.get(name)
        if fn is None:
            check(f"{name} exists", False, "missing")
            continue
        loop = next((s for s in ast.walk(fn) if isinstance(s, ast.While)), None)
        if loop is None:
            check(f"{name} has a loop", False, "no while loop")
            continue
        guarded: list = []
        bare: list = []
        collect(loop.body, False, guarded, bare)
        # Only the trailing sleep may sit outside the guard; it paces the pass.
        unguarded = [t for t in bare if "sleep(" not in t and "except" not in t]
        check(
            f"{name} survives one bad pass (else: {symptom})",
            not unguarded,
            str(unguarded[:3]),
        )


def test_dht_reports_progress_during_a_lookup() -> None:
    """A lookup must publish progress, not a flat "connecting" for 25 seconds.

    The first iterative lookup legitimately takes ~20-25 s.  Reporting
    "connecting" with zero answered nodes for the whole of it is
    indistinguishable from a dead DHT, which is how "mainline doesn't work" gets
    reported for a feature that is in fact working.

    Also: the final number must be *this* lookup's count, not a high-water
    mark, or it stays flatteringly high after the network has gone away.
    """
    print("\n-- dht: progress during a lookup --")
    rendezvous = MainlineRendezvous(on_peers=lambda peers, ih: None, interval=600.0)
    rendezvous._running = True
    rendezvous._seeds = [("1.1.1.1", 6881), ("2.2.2.2", 6881), ("3.3.3.3", 6881)]

    observed: list = []

    def fake_rpc(sock, ip, port, method, args):
        # Record what the UI would see *while* the lookup is still running.
        observed.append(rendezvous.status())
        return {b"t": b"\x00\x00", b"y": b"r", b"r": {b"id": b"0" * 20, b"nodes": b""}}

    rendezvous._rpc = fake_rpc  # type: ignore[method-assign]
    rendezvous._stats["state"] = "connecting"
    _peers, responded = rendezvous._get_peers(None, network_infohash("FNC-PROGRESS01"), None)

    check("every seed answered", responded >= 3, str(responded))
    check("the lookup was observed", bool(observed))
    # The first observation is taken before the first reply is counted, so the
    # progress must appear from the second onwards — not necessarily the first.
    check("progress is visible while the lookup is still running",
          any(int(o["responding_nodes"]) >= 1 for o in observed),
          str([int(o["responding_nodes"]) for o in observed]))
    check("the state stops claiming plain 'connecting'",
          any(o["state"] != "connecting" for o in observed),
          str([o["state"] for o in observed]))

    # A lookup that reaches nobody must *report* nobody — the loop assigns the
    # count rather than keeping a high-water mark, or the number would stay
    # flatteringly high after the network went away.
    rendezvous._rpc = lambda *a, **k: None  # type: ignore[method-assign]
    _peers, silent = rendezvous._get_peers(None, network_infohash("FNC-PROGRESS02"), None)
    check("a silent lookup reports nobody", silent == 0, str(silent))
    rendezvous._running = False


def test_dht_presence_visibility() -> None:
    """Fi.Net must keep announcing itself on the DHT, and count what it finds.

    Two things here are easy to get wrong and expensive to notice in the field:

    * the announce ping has to repeat on its own cadence, *not* on the lookup
      sweep — a lookup blocks for seconds, and a node that has just started is
      invisible to the swarm exactly when somebody is trying to find it;
    * "how many Fi.Net nodes can the DHT see" has to be a live count of
      distinct addresses, not a running total that only ever grows.
    """
    print("\n-- DHT presence visibility --")

    class FakeSock:
        """Records what would have gone on the wire."""

        def __init__(self) -> None:
            self.sent: list = []

        def sendto(self, data, addr):  # noqa: D102
            self.sent.append((time.monotonic(), addr, data))
            return len(data)

        def close(self) -> None:  # noqa: D102
            pass

    rendezvous = MainlineRendezvous(on_peers=lambda peers, ih: None)
    check("the announce cadence is the requested 0.25-0.75 s",
          rendezvous.presence_window == (0.25, 0.75), str(rendezvous.presence_window))

    rendezvous._good_nodes = [("198.51.100.1", 6881), ("198.51.100.2", 6881)]
    rendezvous._seeds = [("198.51.100.3", 6881)]
    rendezvous._running = True
    rendezvous.presence_window = (0.1, 0.1)  # same logic, faster to observe
    rendezvous._next_presence = time.monotonic()

    sock = FakeSock()
    thread = threading.Thread(target=rendezvous._presence_loop, args=(sock,), daemon=True)
    thread.start()
    time.sleep(1.0)
    rendezvous._presence_stop.set()
    thread.join(timeout=2.0)

    check("the presence loop stops when asked", not thread.is_alive())
    many = len(sock.sent)
    check("presence repeats on its own cadence", many >= 5, f"{many} pings in 1.0 s")

    # Every packet must be a find_node aimed at our own node id: in BEP 5 the
    # *query* is the message, because the receiver files the sender in its
    # routing table.  Aiming it anywhere else would announce the wrong thing.
    shapes = []
    for _ts, _addr, data in sock.sent:
        try:
            msg = bdecode(data)
        except Exception:
            shapes.append(None)
            continue
        shapes.append((msg.get(b"q"), (msg.get(b"a") or {}).get(b"target")))
    check("every ping is a find_node for our own node id",
          bool(shapes) and all(s == (b"find_node", rendezvous.node_id) for s in shapes))
    known = {("198.51.100.1", 6881), ("198.51.100.2", 6881)}
    check("pings only go to nodes that answered us",
          bool(sock.sent) and all(addr in known for _t, addr, _d in sock.sent))
    counters = rendezvous.status()
    check("the ping counter matches the packets sent",
          counters["presence_pings"] == many == counters["packets_sent"],
          f"pings={counters['presence_pings']} sent={counters['packets_sent']}")

    # With one known node the random pick cannot spread the load, so the
    # cadence has to back off rather than hammer a single host.
    single = MainlineRendezvous(on_peers=lambda peers, ih: None)
    single._good_nodes = [("198.51.100.9", 6881)]
    single._running = True
    single.presence_window = (0.1, 0.1)
    single._next_presence = time.monotonic()
    sock2 = FakeSock()
    thread2 = threading.Thread(target=single._presence_loop, args=(sock2,), daemon=True)
    thread2.start()
    time.sleep(1.0)
    single._presence_stop.set()
    thread2.join(timeout=2.0)
    check("a lone known node is not hammered", len(sock2.sent) < many,
          f"{len(sock2.sent)} pings vs {many}")

    fresh = MainlineRendezvous(on_peers=lambda peers, ih: None)
    check("there is nobody to announce to before the first answer",
          fresh._presence_ping(FakeSock()) is False)
    check("a failed ping is not counted", fresh.status()["presence_pings"] == 0)

    print("\n-- Fi.Net peers found through the DHT --")
    rendezvous._finet_peers.clear()
    rendezvous._record_finet_peers([("203.0.113.5", 4001), ("203.0.113.6", 4002)])
    check("distinct Fi.Net nodes are counted", rendezvous.finet_peer_count() == 2)
    rendezvous._record_finet_peers([("203.0.113.5", 4001)])
    check("seeing the same node again does not double-count",
          rendezvous.finet_peer_count() == 2)
    snapshot = rendezvous.status()
    check("the status snapshot carries the count", snapshot["finet_peers"] == 2)
    check("both nodes count as live right now", snapshot["finet_peers_recent"] == 2)

    # Age one past the TTL: it must drop out of the live count, and the next
    # write must prune it so the number cannot creep up forever.
    with rendezvous._lock:
        rendezvous._finet_peers[("203.0.113.6", 4002)] = (
            time.monotonic() - rendezvous.FINET_PEER_TTL - 1.0
        )
    check("a stale node is no longer live", rendezvous.finet_peer_count(recent=True) == 1)
    check("a stale node is still known", rendezvous.finet_peer_count() == 2)
    with rendezvous._lock:
        rendezvous._record_finet_peers([("203.0.113.7", 4003)])
    check("recording prunes what has aged out", rendezvous.finet_peer_count() == 2,
          str(sorted(rendezvous._finet_peers)))

    # A node announces the very keys it looks up, so a get_peers answer contains
    # the node's own endpoint.  Counting it would report a swarm of one to a user
    # who is perfectly alone.
    self_aware = MainlineRendezvous(
        on_peers=lambda peers, ih: None,
        own_endpoints=lambda: [("203.0.113.5", 4001), ("2001:db8::1", 4001)],
    )
    counted = self_aware._record_finet_peers(
        [("203.0.113.5", 4001), ("203.0.113.6", 4002)]
    )
    check("our own endpoint is not counted as another node", counted == 1, str(counted))
    check("our own endpoint is not even remembered",
          ("203.0.113.5", 4001) not in self_aware._finet_peers,
          str(sorted(self_aware._finet_peers)))
    alone = MainlineRendezvous(
        on_peers=lambda peers, ih: None, own_endpoints=lambda: [("203.0.113.9", 4009)]
    )
    check("a lone node sees a swarm of zero, not of one",
          alone._record_finet_peers([("203.0.113.9", 4009)]) == 0)
    check("a node that cannot tell its own address still counts peers",
          MainlineRendezvous(on_peers=lambda peers, ih: None)._record_finet_peers(
              [("203.0.113.30", 5000)]
          ) == 1)
    check("a malformed peer entry is skipped rather than raising",
          MainlineRendezvous(on_peers=lambda peers, ih: None)._record_finet_peers(
              [(None, None), ("203.0.113.31", "not-a-port"), ("203.0.113.32", 5001)]
          ) == 1)

    # STUN can fail while the DHT still answers: then the endpoint probe knows
    # only local addresses, and our own announcement — (real public IP,
    # announced port) — comes back from the lookup as a phantom peer.  The
    # routers report how they see us (BEP 42 "ip"), and that alone must be
    # enough to subtract ourselves from the count.
    import socket as _socket
    from finet.network.mainline_dht import bencode as _bencode

    external = _socket.inet_aton("203.0.113.50") + (51234).to_bytes(2, "big")
    blind = MainlineRendezvous(
        on_peers=lambda peers, ih: None,
        own_endpoints=lambda: [("127.0.0.1", 9401), ("192.168.1.10", 9401)],
    )
    blind.register(mesh_infohash(), 9401)
    blind._note_observed_ip({b"ip": external})
    counted = blind._record_finet_peers(
        [("203.0.113.50", 9401), ("203.0.113.51", 9401)]
    )
    check("with STUN down the DHT-observed address still excludes ourselves",
          counted == 1, str(counted))
    check("the phantom self-peer is not remembered",
          ("203.0.113.50", 9401) not in blind._finet_peers,
          str(sorted(blind._finet_peers)))
    check("another node behind the same NAT is still counted",
          blind._record_finet_peers([("203.0.113.50", 9402)]) == 1)
    check("an observed IP does not swallow unrelated ports",
          blind.finet_peer_count() == 2, str(blind.finet_peer_count()))

    # A phantom already counted before the first router answer must be removed
    # as soon as we learn our external address, not linger until the TTL.
    late = MainlineRendezvous(
        on_peers=lambda peers, ih: None, own_endpoints=lambda: [("127.0.0.1", 9401)]
    )
    late.register(mesh_infohash(), 9401)
    check("before any answer the phantom is counted",
          late._record_finet_peers([("203.0.113.60", 9401)]) == 1)
    late._note_observed_ip({b"ip": _socket.inet_aton("203.0.113.60") + b"\xc0\x00"})
    check("learning our address removes the already-counted phantom",
          late._record_finet_peers([("203.0.113.60", 9401)]) == 0
          and late.finet_peer_count() == 0,
          str(sorted(late._finet_peers)))

    # A lookup-only node (announce port 0) never appears in a swarm, so an
    # observed IP must not exclude anything for it.
    lookup_only = MainlineRendezvous(on_peers=lambda peers, ih: None)
    lookup_only.register(mesh_infohash(), 0)
    lookup_only._note_observed_ip({b"ip": external})
    check("a node that never announces keeps counting peers on its own IP",
          lookup_only._record_finet_peers([("203.0.113.50", 9401)]) == 1)

    before = list(blind._observed_ips)
    blind._note_observed_ip({b"ip": b"short"})
    blind._note_observed_ip({b"ip": "203.0.113.50"})
    blind._note_observed_ip({})
    check("a malformed observed-ip field is ignored", blind._observed_ips == before,
          str(blind._observed_ips))
    for octet in range(20):
        blind._note_observed_ip({b"ip": _socket.inet_aton(f"198.51.100.{octet}") + b"\x1a\xe1"})
    check("the observed-address pool stays bounded", len(blind._observed_ips) <= 8,
          str(len(blind._observed_ips)))

    # End to end through the real RPC path: a router answer carrying the BEP 42
    # field must land in the observed pool without any extra wiring.
    class AnsweringSock:
        def __init__(self):
            self.last_query = None

        def sendto(self, data, addr):
            self.last_query = bdecode(data)
            return len(data)

        def settimeout(self, _t):
            pass

        def recvfrom(self, _n):
            query = self.last_query
            body = {b"id": query[b"a"][b"id"], b"ip": external}
            return _bencode({b"t": query[b"t"], b"y": b"r", b"r": body}), ("198.51.100.7", 6881)

        def close(self):
            pass

    rpc_probe = MainlineRendezvous(on_peers=lambda peers, ih: None)
    answer = rpc_probe._rpc(
        AnsweringSock(), "198.51.100.7", 6881, "ping", {b"id": rpc_probe.node_id}
    )
    check("a router answer is returned", answer is not None)
    check("the RPC records the external address the router sees",
          rpc_probe._observed_ips == ["203.0.113.50"], str(rpc_probe._observed_ips))

    # The exclusion only works because the node hands the rendezvous its own
    # advertised endpoints.  Drop that one kwarg and every lone node is back to
    # reporting a phantom peer, which no amount of counting logic can detect.
    import finet.network.node as node_mod

    wired = FinetNode(make_account("ownendpoints"), port=0)
    captured: dict = {}

    class _Recording:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def __getattr__(self, _name):
            return lambda *a, **k: None

    real_rendezvous = node_mod.MainlineRendezvous
    node_mod.MainlineRendezvous = _Recording
    try:
        wired._start_rendezvous()
    finally:
        node_mod.MainlineRendezvous = real_rendezvous
    probe = captured.get("own_endpoints")
    check("the node hands the rendezvous its own endpoint probe",
          probe == wired._own_tcp_endpoints, repr(captured.get("own_endpoints")))
    check("the probe answers with (host, port) pairs",
          callable(probe)
          and all(isinstance(row, tuple) and len(row) == 2 for row in probe()),
          str(probe() if callable(probe) else None))

    # End to end through the real loop: what a lookup returns must land in the
    # number the Settings panel reads.
    live = MainlineRendezvous(
        on_peers=lambda peers, ih: None,
        interval=600.0,
        own_endpoints=lambda: [("203.0.113.20", 5001)],
    )
    live._resolve_seeds = lambda: None
    live._ensure_socket = lambda: FakeSock()
    live._get_peers = lambda sock, target, port: (
        {("203.0.113.20", 5001), ("203.0.113.21", 5002)},
        3,
    )
    live.register(mesh_infohash(), 9401)
    live.start()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and live.finet_peer_count() < 1:
        time.sleep(0.05)
    live_snapshot = live.status()
    live.stop()
    check("a lookup result reaches the Fi.Net peer count",
          live_snapshot["finet_peers"] == 1, str(live_snapshot["finet_peers"]))
    check("the loop's own endpoint is the one left out",
          ("203.0.113.20", 5001) not in live._finet_peers,
          str(sorted(live._finet_peers)))
    check("the snapshot reports the answered node count",
          live_snapshot["responding_nodes"] == 3, str(live_snapshot["responding_nodes"]))
    check("the snapshot reports the connection state",
          live_snapshot["state"] == "connected", str(live_snapshot["state"]))
    check("stopping clears the presence thread", live._presence_thread is None)


def test_nat_layer() -> None:
    """The port-mapping layer must never raise, whatever the network does."""
    print("\n-- port mapping layer --")
    from finet.network import nat

    check("gateway candidates never raise", isinstance(nat.gateway_candidates(), list))
    check("describe never raises", isinstance(nat.describe(), str))
    result = nat.open_port(0)
    check("mapping port 0 is refused cleanly", not result.ok and bool(result.error))
    check("a refused mapping explains itself", isinstance(result.summary(), str))

    mapping = nat.PortMapping(ok=True, method="upnp", internal_port=9400, external_port=9400,
                              external_ip="203.0.113.7")
    check("summary renders a mapping", "203.0.113.7:9400" in mapping.summary())
    nat.close_port(9400, "TCP", nat.PortMapping(ok=False))
    nat.close_port(9400, "TCP", None)
    check("closing a non-mapping is a no-op", True)


def test_node_status_snapshot() -> None:
    """The status snapshot must be complete enough for the Network panel."""
    print("\n-- node status snapshot --")
    node = FinetNode(make_account("status"), port=0)
    snapshot = node.network_status()
    for key in ("mode", "dht", "bootstrap", "nat", "port", "peers", "networks", "dht_routers"):
        check(f"snapshot has '{key}'", key in snapshot)
    for key in ("state", "seeds", "responding_nodes", "peers_found", "lookups", "keys", "last_error"):
        check(f"dht snapshot has '{key}'", key in snapshot["dht"])
    check("a fresh node has no peers", snapshot["peers"] == 0)
    check("a fresh node reports the default mode", snapshot["mode"] == DEFAULT_TRANSPORT_MODE)


def test_listener_binds_one_port() -> None:
    """Every address family must answer on the advertised port.

    ``start_server(host=None, port=0)`` binds IPv6 and IPv4 with two separate
    calls, and with port 0 the kernel hands each family its own ephemeral port.
    A node that fell back to an ephemeral port therefore advertised one number
    and answered on another, so every IPv4 dial to it was refused — even from
    the same machine.
    """
    print("\n-- listener port agreement --")

    async def main() -> None:
        node = FinetNode(make_account("listener"), port=0)
        await node.start()
        peer = FinetNode(make_account("dialer", transport_mode=TRANSPORT_CONNECTIONS), port=0)
        await peer.start()
        try:
            for each in (node, peer):
                if each._rendezvous:
                    each._rendezvous.stop()
                    each._rendezvous = None

            ports = sorted({s.getsockname()[1] for s in (node._server.sockets or [])})
            check("the listener bound at least one socket", bool(ports))
            check("every address family shares one port", len(ports) == 1, f"ports={ports}")
            check("the advertised port is the bound port", node.port == ports[0],
                  f"advertised={node.port} bound={ports}")

            # The proof that matters: another node dials the advertised port.
            conn = await peer.dial("127.0.0.1", node.port)
            check("a peer reaches the advertised port", conn is not None,
                  f"err={peer._dial_error.get(('127.0.0.1', node.port), '-')!r}")
        finally:
            await peer.stop()
            await node.stop()

    run(main())


def test_announced_port() -> None:
    """The public address must carry the port the router actually forwards.

    NAT-PMP answers with the port the router *assigned*, which need not be the
    one we asked for, and UPnP implementations are known to ignore
    ``NewExternalPort``.  A node that advertises its listen port in that case
    publishes an address nothing forwards: the LAN keeps working (no
    translation happens there) while every dial from the internet is refused or
    times out.  That is precisely the user's report — "still does not work
    outside the local network" — so this is the regression test for it.
    """
    print("\n-- announced external port --")
    from finet.network.nat import PortMapping

    node = FinetNode(make_account("announced"), port=0)

    check("with no mapping the listen port is announced", node.announced_port() == node.port,
          f"port={node.port}")

    node.nat_mapping = PortMapping(ok=False, error="no gateway found")
    check("a failed mapping falls back to the listen port", node.announced_port() == node.port)

    node.nat_mapping = PortMapping(ok=True, method="upnp", internal_port=node.port,
                                   external_port=0, external_ip="203.0.113.7")
    check("a mapping without an external port falls back", node.announced_port() == node.port)

    # The router renumbered us on the way out.  This is the case that used to
    # publish an unforwarded port.
    node.nat_mapping = PortMapping(ok=True, method="natpmp", internal_port=node.port,
                                   external_port=51234, external_ip="203.0.113.7")
    check("the router-assigned external port wins", node.announced_port() == 51234,
          f"got={node.announced_port()}")

    addresses = node._advertised_addresses("203.0.113.7")
    public = [a for a in addresses if "203.0.113.7" in a]
    lan = [a for a in addresses if "203.0.113.7" not in a]
    check("the public address carries the external port",
          bool(public) and all(a.endswith(":51234") for a in public), f"public={public}")
    check("the LAN addresses keep the listen port",
          bool(lan) and all(a.endswith(f":{node.port}") for a in lan), f"lan={lan}")
    check("the public entry is offered first", addresses and addresses[0] == public[0],
          f"addresses={addresses}")

    # An out-of-range answer is a broken router, not a port to advertise.
    node.nat_mapping = PortMapping(ok=True, method="upnp", internal_port=node.port,
                                   external_port=70000, external_ip="203.0.113.7")
    check("an impossible external port is ignored", node.announced_port() == node.port,
          f"got={node.announced_port()}")


def test_account_persistence() -> None:
    """The new settings must round-trip through the account file."""
    print("\n-- settings persistence --")
    import tempfile
    from pathlib import Path

    from finet.core import account as account_mod

    original = account_mod.USERS_DIR
    with tempfile.TemporaryDirectory() as tmp:
        account_mod.USERS_DIR = Path(tmp)
        try:
            account = make_account("persist")
            update_mutable_profile(
                account, "pw",
                transport_mode=TRANSPORT_BOOTSTRAP,
                dht_network=DHT_NETWORK_CUSTOM,
                dht_routers=["a.example:1"],
                bootstrap_peers=["tcp://b.example:2"],
            )
            check("transport mode persisted", account.transport_mode == TRANSPORT_BOOTSTRAP)
            check("dht network persisted", account.dht_network == DHT_NETWORK_CUSTOM)
            check("dht routers persisted", account.dht_routers == ["a.example:1"])
            check("bootstrap peers persisted", account.bootstrap_peers == ["tcp://b.example:2"])

            reloaded = Account.from_dict(account.to_dict())
            check("transport mode survives a reload", reloaded.transport_mode == TRANSPORT_BOOTSTRAP)
            check("dht routers survive a reload", reloaded.dht_routers == ["a.example:1"])

            # An account written before this feature existed: every original
            # field is present, the new ones are simply absent.
            legacy_data = make_account("legacy").to_dict()
            for key in ("transport_mode", "dht_network", "dht_routers", "nat_enabled"):
                legacy_data.pop(key, None)
            legacy = Account.from_dict(legacy_data)
            check("an older account file defaults to the DHT", legacy.transport_mode == "dht")
            check("an older account file has no custom routers", legacy.dht_routers == [])
            check("an older account file keeps the built-in network",
                  legacy.dht_network == DHT_NETWORK_MAINLINE)
        finally:
            account_mod.USERS_DIR = original


def test_account_file_roundtrip() -> None:
    """An account must survive being saved more than once.

    ``save_account`` re-reads the existing file before it rewrites it, to make
    sure the locked identity fields have not drifted.  The file layout used to
    assume a 16-byte ``password_salt`` and take exactly those 16 bytes back,
    while the salt is really a free-form hex string — several callers supply a
    32-byte one.  Such a file was written happily and then failed to decrypt on
    the very next save, so the *second* write raised ``InvalidTag``, which the
    panel turns into a modal error dialog.  Nothing caught it because no test
    saved the same account twice.  This does, and it pins the format.
    """
    print("\n-- account file round-trip --")
    import base64
    import tempfile
    from pathlib import Path

    from finet.core import account as account_mod
    from finet.core.crypto import aes_encrypt, derive_key, hash_password

    original = account_mod.USERS_DIR
    with tempfile.TemporaryDirectory() as tmp:
        account_mod.USERS_DIR = Path(tmp)
        try:
            # A helper-built account carries a 32-byte salt.
            account = make_account("roundtrip")
            check("the fixture uses a non-16-byte salt",
                  len(bytes.fromhex(account.password_salt)) == 32,
                  f"bytes={len(bytes.fromhex(account.password_salt))}")

            for step in range(3):
                update_mutable_profile(
                    account, "pw",
                    transport_mode=TRANSPORT_BOOTSTRAP if step % 2 else TRANSPORT_DHT,
                    dht_routers=[f"r{step}.example:1"],
                )
            check("an account can be saved repeatedly",
                  account.dht_routers == ["r2.example:1"])
            stored = account_mod.load_account_raw(account_mod.account_path("roundtrip"), "pw")
            check("the last write is readable", stored["dht_routers"] == ["r2.example:1"],
                  f"routers={stored.get('dht_routers')}")
            check("the salt survived the round-trip",
                  stored["password_salt"] == account.password_salt)

            # A registered account keeps the 16-byte salt it always had.
            registered = account_mod.register_account("registered", "secret", "#fff", "V", "V")
            update_mutable_profile(registered, "secret", dht_routers=["z.example:9"])
            stored = account_mod.load_account_raw(
                account_mod.account_path("registered"), "secret")
            check("a registered account still round-trips",
                  stored["dht_routers"] == ["z.example:9"])

            # And files written by the previous build must keep loading.
            _hash, salt_hex = hash_password("secret")
            key = derive_key("secret", bytes.fromhex(salt_hex))
            blob = aes_encrypt(key, b'{"name": "legacy"}', aad=b"finet.fdbt.v1")
            legacy = Path(tmp) / "legacy.fdbt"
            legacy.write_bytes(base64.b64encode(b"FDBT1" + bytes.fromhex(salt_hex) + blob))
            check("an account file from the previous build still loads",
                  account_mod.load_account_raw(legacy, "secret") == {"name": "legacy"})
        finally:
            account_mod.USERS_DIR = original


def test_thread_status_roundtrip() -> None:
    """The status signal must reach a slot, and the settings ops must apply.

    ``node.network_status()`` and ``NetworkSettingsTab.apply_status()`` are
    tested separately, which leaves the wiring *between* them uncovered: a typo
    in an op name, a missing ``_emit_status()``, or a signal connected to the
    wrong slot would all still pass and only show up as a Network panel that
    never updates.  So this drives the real ``NetworkThread`` and the real
    panel.

    The account points the DHT at an unreachable router and disables NAT, so the
    test never touches the public DHT or the local router.
    """
    print("\n-- network thread -> UI status round-trip --")
    from PyQt6.QtCore import QEventLoop, QTimer

    from finet.network.thread import NetworkThread
    from finet.ui.network_settings import NetworkSettingsTab

    app = qt_app()
    account = make_account(
        "threadstatus",
        transport_mode=TRANSPORT_CONNECTIONS,
        dht_network=DHT_NETWORK_CUSTOM,
        dht_routers=["127.0.0.1:1"],
        nat_enabled=False,
    )
    thread = NetworkThread(account)
    thread.port = 0
    snapshots: list = []
    thread.network_status.connect(snapshots.append)

    def wait_until(predicate, timeout_ms: int = 20000) -> bool:
        """Spin the Qt event loop until ``predicate()`` holds or time runs out."""
        if predicate():
            return True
        loop = QEventLoop()
        poll = QTimer()
        poll.setInterval(50)
        poll.timeout.connect(lambda: loop.quit() if predicate() else None)
        poll.start()
        guard = QTimer()
        guard.setSingleShot(True)
        guard.timeout.connect(loop.quit)
        guard.start(timeout_ms)
        loop.exec()
        poll.stop()
        guard.stop()
        return bool(predicate())

    def latest() -> dict:
        return snapshots[-1] if snapshots else {}

    thread.start()
    try:
        check("the network thread starts", wait_until(lambda: thread.node is not None))
        check("the thread emits an initial status", wait_until(lambda: bool(snapshots)),
              f"snapshots={len(snapshots)}")

        first = snapshots[0] if snapshots else {}
        check("the initial snapshot carries the transport mode",
              first.get("mode") == TRANSPORT_CONNECTIONS, f"mode={first.get('mode')}")
        check("the initial snapshot carries the custom DHT network",
              first.get("dht_routers") == ["127.0.0.1:1"],
              f"routers={first.get('dht_routers')}")

        # The loop must keep pushing, not just fire once during startup.
        check("the status loop repeats", wait_until(lambda: len(snapshots) >= 2, 15000),
              f"snapshots={len(snapshots)}")

        # op: set_transport_mode
        thread.submit({"op": "set_transport_mode", "mode": TRANSPORT_BOOTSTRAP,
                       "peers": ["tcp://boot.invalid:1"]})
        check("set_transport_mode reaches the node and re-emits",
              wait_until(lambda: latest().get("mode") == TRANSPORT_BOOTSTRAP, 15000),
              f"mode={latest().get('mode')}")
        addresses = [a["address"] for a in (latest().get("bootstrap") or {}).get("addresses", [])]
        check("the switched snapshot lists the new bootstrap address",
              addresses == ["tcp://boot.invalid:1"], f"addresses={addresses}")

        # op: set_dht_network
        thread.submit({"op": "set_dht_network", "network": DHT_NETWORK_CUSTOM,
                       "routers": ["dht.example.net:6881"]})
        check("set_dht_network reaches the node and re-emits",
              wait_until(lambda: latest().get("dht_routers") == ["dht.example.net:6881"], 15000),
              f"routers={latest().get('dht_routers')}")

        # op: set_bootstrap with an empty list
        thread.submit({"op": "set_bootstrap", "peers": []})
        check("set_bootstrap clears the address list",
              wait_until(lambda: not (latest().get("bootstrap") or {}).get("addresses"), 15000),
              f"addresses={(latest().get('bootstrap') or {}).get('addresses')}")

        # The point of the whole chain: the snapshot must render into the panel.
        tab = NetworkSettingsTab(account, "pw")
        try:
            tab.apply_status(latest())
            check("the snapshot renders into the Settings panel",
                  tab.dht_state_label.text() not in ("", "—"),
                  f"dht={tab.dht_state_label.text()[:60]}")
            check("the peers readout is populated",
                  tab.peers_label.text() not in ("", "—"), f"peers={tab.peers_label.text()}")
            check("the bootstrap readout is populated",
                  tab.bootstrap_status_label.text() not in ("", "—"),
                  f"boot={tab.bootstrap_status_label.text()[:60]}")
        finally:
            tab.deleteLater()
    finally:
        thread.stop_network()
        thread.wait(20000)
        app.processEvents()

    check("the thread shuts down cleanly", not thread.isRunning())


def _force_role(node, role: str) -> None:
    """Pin a node's relay role so a test does not depend on the sandbox's NAT."""
    node.role = role
    node.refresh_role = lambda: role


def _make_hard_nat(node) -> None:
    """Simulate carrier-grade NAT: the node can never accept *or* open a connection.

    A 4G node sits behind symmetric NAT — nobody can open a connection to it,
    and UDP hole punching fails.  ``_real_dial`` is kept so the test can set up
    the single outbound connection to the relay by hand.

    This has to be applied *before* ``start()``, and it has to cover both
    directions:

    * **Outbound.**  Three nodes on one machine find each other through the DHT
      rendezvous within a second of starting, and a pre-existing direct
      connection would make the whole test prove nothing — so ``dial`` and the
      UDP path are blocked.
    * **Inbound.**  Advertising no address is *not* enough.  The other nodes
      still discover this one through LAN mDNS during startup and dial it, and
      that inbound connection is adopted in preference to the outbound one the
      test sets up by hand.  It also carries a ``reachable`` flag captured
      before the test pins the roles, so ``ensure_relay`` then sees no candidate
      and the client never registers.  Binding no listener at all is what a
      carrier-grade-NAT node actually looks like, so the port number stays
      plausible (a peer rejects a port of 0) while nothing can connect to it.
    """
    node._real_dial = node.dial

    async def dial_blocked(host, port):
        return None

    async def no_udp(*_args, **_kwargs):
        return False

    async def bind_nothing() -> None:
        node.port = FinetNode._pick_free_port()
        node._server = None

    node.dial = dial_blocked
    node._send_udp_addr = no_udp
    node._advertised_addresses = lambda public_ip="": []
    node._advertised_udp_addresses = lambda: []
    node._bind_server = bind_nothing


def test_relay_carries_hard_nat_clients() -> None:
    """Two nodes that cannot be dialled must still reach each other.

    This is the 4G case: neither node can accept an inbound connection, so no
    amount of rendezvous helps them.  A third node that *can* be dialled carries
    their traffic, and it must learn the return route — otherwise a reply would
    need the original sender to be dialable, which is exactly what it is not.
    """
    print("\n-- relay carries hard-NAT clients --")

    async def main() -> None:
        # An unreachable DHT router keeps the whole test off the public network.
        offline = dict(dht_network=DHT_NETWORK_CUSTOM, dht_routers=["127.0.0.1:1"],
                       nat_enabled=False)
        relay_account = make_account("relaynode", **offline)
        client_a = make_account("clientA", **offline)
        client_b = make_account("clientB", **offline)
        direct_d = make_account("directD", **offline)

        node_r = FinetNode(relay_account, port=0)
        node_a = FinetNode(client_a, port=0)
        node_b = FinetNode(client_b, port=0)
        node_d = FinetNode(direct_d, port=0)
        for node in (node_a, node_b):
            _make_hard_nat(node)
        for node in (node_r, node_a, node_b, node_d):
            await node.start()
        try:
            for node in (node_r, node_a, node_b, node_d):
                if node._rendezvous:
                    node._rendezvous.stop()
                    node._rendezvous = None
                # LAN discovery would let these same-machine nodes cross-connect
                # during start(), before the roles are pinned below — and the
                # hello captured on that early link records the relay's natural
                # (non-DIRECT) role, so it would never be picked as a relay
                # candidate.  Stop it for the same reason the rendezvous is
                # stopped: this test builds its topology by hand.
                if node._lan:
                    node._lan.stop()
                    node._lan = None

            _force_role(node_r, ROLE_DIRECT)
            _force_role(node_d, ROLE_DIRECT)
            for node in (node_a, node_b):
                _force_role(node, ROLE_RELAYED)
            node_r.announce_relay_presence()

            # Startup discovery can already have connected the two direct
            # nodes.  That handshake captured the pre-pin roles, and dial()
            # would reuse the stale socket instead of performing the handshake
            # this test observes.
            for node in (node_r, node_d):
                for peer in list(node.peers.values()):
                    peer.close()
            for _ in range(50):
                if not node_r.peers and not node_d.peers:
                    break
                await asyncio.sleep(0.05)

            # The two hard-NAT clients can only open a connection out to the relay.
            conn_a = await node_a._real_dial("127.0.0.1", node_r.port)
            conn_b = await node_b._real_dial("127.0.0.1", node_r.port)
            conn_d = await node_d.dial("127.0.0.1", node_r.port)
            check("the clients can dial the relay", bool(conn_a and conn_b and conn_d))
            check("a hard-NAT client cannot dial another hard-NAT client",
                  await node_a.dial("127.0.0.1", node_b.port) is None)
            check("the two hard-NAT clients are not already connected",
                  node_b.peer_id not in node_a.peers,
                  f"peers={[p.profile.get('name') for p in node_a.peers.values()]}")

            # Roles change while a link stays up.  The heartbeat repeats the
            # reachability flags, and relay routing must follow them: captured
            # once at handshake time, a relay that became direct later would
            # never be used.
            check("the fresh handshake carries the pinned relay role", conn_d.reachable)
            conn_d.reachable = False
            conn_d.relay_nid = ""
            await node_d._dispatch(
                conn_d,
                {
                    "action": "hello",
                    "protocol": "finet/control",
                    "payload": {
                        "reachable": True,
                        "relay_nid": relay_account.nid,
                        "port": node_r.port,
                    },
                },
            )
            check("a heartbeat hello refreshes the peer's relay flags",
                  conn_d.reachable and conn_d.relay_nid == relay_account.nid
                  and conn_d.listen_port == node_r.port,
                  f"reachable={conn_d.reachable} relay={conn_d.relay_nid}")

            check("a hard-NAT client registers with the relay", await node_a.ensure_relay())
            check("the second client registers too", await node_b.ensure_relay())
            check("the relay reports both clients",
                  node_r.relay_service.load == 2, f"load={node_r.relay_service.load}")
            check("a client records which relay it uses",
                  node_a.relay_nid == relay_account.nid, f"relay={node_a.relay_nid[:12]}")
            check("a client announces how to reach it",
                  relay_path_for(node_a.dht, client_a.nid) == relay_account.nid,
                  f"path={relay_path_for(node_a.dht, client_a.nid)[:12]}")
            check("the relay advertises itself so strangers can find it",
                  any(c["nid"] == relay_account.nid for c in node_a.relay_candidates()))

            # ── client -> client, both behind hard NAT ──────────────────────
            got_b: list = []
            node_b.on_packet = lambda pid, pkt: got_b.append((pid, pkt))
            sent = await node_a.send_to_nid(
                client_b.nid,
                {
                    "action": "msg",
                    "protocol": PROTOCOL_T2T,
                    "payload": {"msg_id": "relay-1", "to_nid": client_b.nid, "text": "hi"},
                },
            )
            check("send_to_nid falls back to the relay", sent)
            for _ in range(50):
                await asyncio.sleep(0.1)
                if got_b:
                    break
            check("the relayed packet reached the other hard-NAT client", bool(got_b),
                  f"received={len(got_b)}")
            if got_b:
                peer_id, packet = got_b[0]
                check("the relayed packet kept its payload",
                      (packet.get("payload") or {}).get("text") == "hi")
                check("the relayed packet is attributed to the real sender",
                      (packet.get("payload") or {}).get("msg_id") == "relay-1")

            # ── reply, using the route the relay learned ────────────────────
            got_a: list = []
            node_a.on_packet = lambda pid, pkt: got_a.append((pid, pkt))
            sent_back = await node_b.send_to_nid(
                client_a.nid,
                {
                    "action": "msg",
                    "protocol": PROTOCOL_T2T,
                    "payload": {"msg_id": "relay-2", "to_nid": client_a.nid, "text": "got it"},
                },
            )
            check("the reply is routed back through the relay", sent_back)
            for _ in range(50):
                await asyncio.sleep(0.1)
                if got_a:
                    break
            check("the reply reached the original sender", bool(got_a), f"received={len(got_a)}")

            # ── a direct peer that never registered ────────────────────────
            # This is the case the `routes` map exists for: the reply has to go
            # back down the connection the request arrived on.
            got_a2: list = []
            node_a.on_packet = lambda pid, pkt: got_a2.append((pid, pkt))
            sent_d = await node_d.send_to_nid(
                client_a.nid,
                {
                    "action": "msg",
                    "protocol": PROTOCOL_T2T,
                    "payload": {"msg_id": "relay-3", "to_nid": client_a.nid, "text": "from D"},
                },
            )
            check("a direct peer can reach a hard-NAT client through the relay", sent_d)
            for _ in range(50):
                await asyncio.sleep(0.1)
                if got_a2:
                    break
            check("the relay learned the return route for a non-registered peer",
                  bool(got_a2) and direct_d.nid in node_r.relay_service.routes,
                  f"route_learned={direct_d.nid in node_r.relay_service.routes}")

            # ── the relay must not be a loop ───────────────────────────────
            stats = node_r.relay_service.status()
            check("the relay counted the traffic it carried",
                  stats["forwarded"] >= 3 and stats["delivered"] >= 3, f"stats={stats}")
            check("no packet was forwarded more times than there were requests",
                  stats["forwarded"] <= 12, f"forwarded={stats['forwarded']}")

            # ── the role must be visible to the UI ─────────────────────────
            snap_r = node_r.network_status()["relay"]
            check("the relay reports its role", snap_r["role"] == ROLE_DIRECT)
            check("the relay reports how many nodes it carries",
                  snap_r["clients"] == 2, f"clients={snap_r['clients']}")
            check("the relay reports its capacity", snap_r["capacity"] > 0)
            snap_a = node_a.network_status()["relay"]
            check("a hard-NAT client reports that it is relayed", snap_a["role"] == ROLE_RELAYED)
            check("a hard-NAT client reports a live relay link",
                  snap_a["relay_connected"] is True)
            check("a hard-NAT client knows how many peers it reaches via relay",
                  snap_a["relayed_peers"] >= 1, f"peers={snap_a['relayed_peers']}")
        finally:
            for node in (node_r, node_a, node_b, node_d):
                await node.stop()

    run(main())


class _RecordingRendezvous:
    """Stands in for the DHT thread and records what a node registers."""

    def __init__(self) -> None:
        self.registered: dict = {}

    def register(self, infohash: bytes, tcp_port: int = 0) -> None:
        self.registered[infohash] = int(tcp_port)

    def unregister(self, infohash: bytes) -> None:
        self.registered.pop(infohash, None)

    def stop(self) -> None:
        pass


def test_relay_discovery_without_gossip() -> None:
    """A hard-NAT node must be able to find a relay without gossip.

    Relay *records* travel through the gossiped DHT store, and gossip needs an
    existing peer.  A node that cannot accept inbound connections has no peer,
    so it never received a record — the deadlock that kept the relay feature
    from ever helping the user it exists for.  The way out is the DHT's own
    peer list under a well-known infohash, which any node can look up knowing
    nobody at all.
    """
    print("\n-- relay discovery without gossip --")

    async def main() -> None:
        offline = dict(dht_network=DHT_NETWORK_CUSTOM, dht_routers=["127.0.0.1:1"],
                       nat_enabled=False)
        relay_account = make_account("relayfinder", **offline)
        client_account = make_account("hardnatfinder", **offline)

        node_r = FinetNode(relay_account, port=0)
        node_c = FinetNode(client_account, port=0)
        # Inbound is blocked, which is what a carrier-grade-NAT node looks like.
        # Outbound dialling is restored below: that is how such a node reaches a
        # relay in the first place, so blocking it here would prove nothing.
        _make_hard_nat(node_c)
        await node_r.start()
        await node_c.start()
        try:
            for node in (node_r, node_c):
                if node._rendezvous:
                    node._rendezvous.stop()
                    node._rendezvous = None
                if node._lan:
                    node._lan.stop()
                    node._lan = None

            _force_role(node_r, ROLE_DIRECT)
            _force_role(node_c, ROLE_RELAYED)

            # ── what each side registers under the shared key ──────────────
            relay_rv = _RecordingRendezvous()
            node_r._rendezvous = relay_rv
            node_r.transport_mode = TRANSPORT_DHT
            node_r.nat_mapping = None
            node_r._sync_relay_announce()
            check("a reachable relay offers itself under the relay infohash",
                  relay_rv.registered.get(relay_infohash()) == node_r.announced_port(),
                  f"registered={relay_rv.registered}")

            client_rv = _RecordingRendezvous()
            node_c._rendezvous = client_rv
            node_c.transport_mode = TRANSPORT_DHT
            node_c._sync_relay_announce()
            check("a hard-NAT node registers look-up-only",
                  client_rv.registered.get(relay_infohash()) == 0,
                  f"registered={client_rv.registered}")

            # ── junk in the peer list must not become a hint ───────────────
            node_c._note_relay_hints([("127.0.0.1", 9), ("0.0.0.0", 9), ("::", 9),
                                      ("", 0), ("198.51.100.4", 0)])
            check("non-routable and incomplete peers are not kept as hints",
                  node_c._relay_hints == [], f"hints={node_c._relay_hints}")

            # ── the hint is the whole point ────────────────────────────────
            lan_ip = node_r._local_ipv4()
            node_c._note_relay_hints([(lan_ip, node_r.port), (lan_ip, node_r.port)])
            check("a routable peer becomes a relay hint",
                  node_c._relay_hints == [(lan_ip, node_r.port)],
                  f"hints={node_c._relay_hints}")

            check("the client has no peers to learn a record from", not node_c.peers)
            check("and the store holds no gossiped relay record",
                  not relay_candidates(node_c.dht, exclude_nid=client_account.nid))

            node_c.dial = node_c._real_dial
            check("a hint alone is enough to reach a relay",
                  await node_c._dial_relay_hints())
            check("the client records which relay it found",
                  node_c.relay_nid == relay_account.nid, f"relay={node_c.relay_nid[:12]}")
            check("the relay carries the client it never gossiped with",
                  node_r.relay_service.load == 1, f"load={node_r.relay_service.load}")
            check("the client announces how to reach it",
                  relay_path_for(node_c.dht, client_account.nid) == relay_account.nid)

            # ── a hint that just failed is not hammered every round ────────
            check("a dead hint is not retried immediately",
                  await node_c._dial_relay_hints() is False)
        finally:
            await node_c.stop()
            await node_r.stop()

    run(main())


def test_relay_key_registered_at_startup() -> None:
    """A real node must register the relay key as it starts, not a heartbeat later.

    The registration was attempted *before* ``self._rendezvous`` was assigned,
    so the helper read ``None`` and returned without registering anything — the
    key only appeared once the first heartbeat ran.  A stubbed rendezvous would
    never have caught that, which is why this drives a real node and inspects
    the real registration table.
    """
    print("\n-- relay key at startup --")

    async def main() -> None:
        offline = dict(dht_network=DHT_NETWORK_CUSTOM, dht_routers=["127.0.0.1:1"],
                       nat_enabled=False)
        reachable = FinetNode(make_account("relaystart", **offline), port=0)
        client = FinetNode(make_account("clientstart", **offline), port=0)
        _force_role(reachable, ROLE_DIRECT)
        _force_role(client, ROLE_RELAYED)
        await reachable.start()
        await client.start()
        try:
            rv = reachable._rendezvous
            check("a real node starts a rendezvous", rv is not None)
            if rv is None:
                return
            check("the relay key is registered without waiting for a heartbeat",
                  relay_infohash() in rv._registered, f"keys={len(rv._registered)}")
            check("a reachable node offers the port the outside world dials",
                  rv._registered.get(relay_infohash()) == reachable.announced_port(),
                  f"registered={rv._registered.get(relay_infohash())} "
                  f"announced={reachable.announced_port()}")
            check("the global mesh is still announced alongside it",
                  mesh_infohash() in rv._registered)

            cv = client._rendezvous
            check("a hard-NAT node watches the relay key instead",
                  cv is not None and cv._registered.get(relay_infohash()) == 0,
                  f"registered={cv._registered.get(relay_infohash()) if cv else None}")

            # The DHT thread hands peers back on this callback; under the relay
            # key they must become hints, not merely dial targets — the dial can
            # fail and the hint has to survive it.
            client._relay_hints.clear()
            client._on_rendezvous_peers([("198.51.100.9", 51234)], relay_infohash())
            check("peers returned under the relay key become hints",
                  ("198.51.100.9", 51234) in client._relay_hints,
                  f"hints={client._relay_hints}")

            # The same peers under any other key are not relays.
            client._relay_hints.clear()
            client._on_rendezvous_peers([("198.51.100.10", 51234)], mesh_infohash())
            check("peers under the mesh key are not treated as relays",
                  client._relay_hints == [], f"hints={client._relay_hints}")
        finally:
            await client.stop()
            await reachable.stop()

    run(main())


def test_relay_role_classification() -> None:
    """The role must follow the network, not a setting."""
    print("\n-- relay role classification --")
    check("a mapped port makes a node directly reachable",
          classify_role(nat_state="mapped") == ROLE_DIRECT)
    check("a public address that is also our address means no NAT",
          classify_role(public_ip="85.121.148.189", local_ip="85.121.148.189") == ROLE_DIRECT)
    check("an inbound connection is proof, whatever NAT says",
          classify_role(nat_state="unavailable", public_ip="203.0.113.7",
                        local_ip="192.168.1.9", inbound_confirmed=True) == ROLE_DIRECT)
    check("no mapping and a translated address means hard NAT",
          classify_role(nat_state="unavailable", public_ip="203.0.113.7",
                        local_ip="192.168.1.9") == ROLE_RELAYED)
    check("an unknown NAT state stays unknown rather than guessing",
          classify_role(nat_state="pending") == ROLE_UNKNOWN)

    # A node that cannot be dialled must never advertise itself as a relay.
    account = make_account("relayopt", nat_enabled=False, relay_enabled=False)
    node = FinetNode(account, port=0)
    _force_role(node, ROLE_DIRECT)
    node.announce_relay_presence()
    check("a node that opted out does not advertise as a relay",
          node.dht.get(f"/finet/relay/{account.nid}") is None)
    check("but it is still reachable itself", node.is_reachable())

    # The opt-out must be reversible at runtime, and turning it back on must
    # re-publish the relay record — otherwise the switch only works at startup.
    node.set_relay_enabled(True)
    node.announce_relay_presence()
    check("opting back in republishes the relay record",
          node.dht.get(f"/finet/relay/{account.nid}") is not None)
    node.set_relay_enabled(False)
    check("the switch reports the new state", node.relay_status()["enabled"] is False)
    check("the switch does not change the detected role",
          node.relay_status()["role"] == ROLE_DIRECT)


def test_relay_settings_surface() -> None:
    """The Network panel must describe the role a user cannot choose.

    The role is derived from the network, so the only way a user can tell
    whether their machine is acting as a free relay is if the panel says so.
    Text assertions alone would pass on a label wired to the wrong snapshot
    key, so this drives the real panel with two real snapshots.
    """
    print("\n-- relay role in Network settings --")
    import tempfile
    from pathlib import Path

    from finet.core import account as account_mod
    from finet.ui import i18n
    from finet.ui.network_settings import NetworkSettingsTab

    qt_app()
    base = {
        "dht": {"state": "connected", "seeds": 1, "responding_nodes": 1,
                "peers_found": 0, "lookups": 0},
        "bootstrap": {"enabled": False, "addresses": [], "connected": 0,
                      "users": 0, "state": "idle"},
        "nat": {"state": "mapped", "method": "upnp", "external_ip": "203.0.113.7",
                "external_port": 9400},
        "port": 9400, "peers": 3, "mode": TRANSPORT_DHT,
    }

    def role_snapshot(**relay_over) -> dict:
        relay = {
            "role": ROLE_DIRECT, "enabled": True, "reachable": True, "confirmed": False,
            "relay_nid": "", "relay_connected": False, "relayed_peers": 0,
            "clients": 4, "routes": 6, "capacity": 64,
            "forwarded": 90, "delivered": 88, "refused": 0, "failed": 1,
        }
        relay.update(relay_over)
        snap = dict(base)
        snap["relay"] = relay
        return snap

    captured: list = []
    # The panel writes every toggle straight through ``update_mutable_profile``
    # -> ``save_account``, which refuses to rewrite an existing account whose
    # locked identity fields differ.  A name left behind in the real users
    # directory would therefore make the *next* run raise, and the error is
    # reported through a modal dialog — which in a headless run blocks forever.
    original_users = account_mod.USERS_DIR
    with tempfile.TemporaryDirectory() as tmp:
        account_mod.USERS_DIR = Path(tmp)
        try:
            for lang in ("RU", "EN"):
                i18n.set_lang(lang)
                tab = NetworkSettingsTab(make_account(f"roleshot{lang}", lang=lang), "pw",
                                         on_relay_changed=captured.append)
                tab.apply_status(role_snapshot())
                text = tab.role_label.text()
                check(f"[{lang}] a mapped port reads as a direct node",
                      i18n.T("conn_role_direct") in text, text)
                check(f"[{lang}] the direct role shows how many nodes it carries",
                      "4" in text and "64" in text, text)
                check(f"[{lang}] the relay switch reflects the account setting",
                      tab.relay_enabled.isChecked() is True)

                tab.apply_status(role_snapshot(role=ROLE_RELAYED, reachable=False,
                                               relay_nid="56D3634001D4A9F2",
                                               relay_connected=True, relayed_peers=2,
                                               clients=0, forwarded=0, delivered=0))
                text = tab.role_label.text()
                check(f"[{lang}] a hard-NAT node reads as a client behind a relay",
                      i18n.T("conn_role_relayed") in text, text)
                check(f"[{lang}] it names the relay it uses", "56D3634001D4" in text, text)

                tab.apply_status(role_snapshot(role=ROLE_UNKNOWN, reachable=False))
                check(f"[{lang}] an undecided role says so instead of guessing",
                      i18n.T("conn_role_unknown") in tab.role_label.text(),
                      tab.role_label.text())

                # Flipping the switch must both persist and tell the network thread.
                tab.relay_enabled.setChecked(False)
                check(f"[{lang}] switching relaying off is reported to the network",
                      captured[-1:] == [False], f"captured={captured[-1:]}")
                check(f"[{lang}] switching relaying off is persisted",
                      tab.account.relay_enabled is False)
                tab.apply_status(role_snapshot(enabled=False))
                text = tab.role_label.text()
                # Opting out must not demote the node: it is still reachable, it
                # just stops offering itself.  "client node" here would be wrong.
                check(f"[{lang}] a disabled reachable node still reads as direct",
                      i18n.T("conn_role_direct") in text, text)
                check(f"[{lang}] the disabled state is spelled out in the panel",
                      i18n.T("conn_role_disabled") in text, text)
                tab.deleteLater()
        finally:
            account_mod.USERS_DIR = original_users

    i18n.set_lang("EN")


def test_dht_status_rendering() -> None:
    """The summary must show the Fi.Net numbers, not just generic DHT chatter.

    "Is anyone there" and "am I being seen" are different questions, and the
    panel only answers the second one if it actually renders the Fi.Net peer
    count and the packet counters.  The secondary totals live in the tooltip,
    so this checks both places.
    """
    print("\n-- DHT status rendering --")
    import tempfile
    from pathlib import Path

    from finet.core import account as account_mod
    from finet.ui import i18n
    from finet.ui.network_settings import NetworkSettingsTab

    qt_app()
    original_users = account_mod.USERS_DIR
    with tempfile.TemporaryDirectory() as tmp:
        account_mod.USERS_DIR = Path(tmp)
        try:
            for lang in ("RU", "EN"):
                i18n.set_lang(lang)
                tab = NetworkSettingsTab(make_account(f"dhtstatus{lang}", lang=lang), "pw")
                tab.apply_status(
                    {
                        "mode": TRANSPORT_DHT,
                        "dht": {
                            "state": "connected",
                            "seeds": 5,
                            "responding_nodes": 4,
                            "peers_found": 42,
                            "finet_peers": 7,
                            "finet_peers_recent": 3,
                            "packets_sent": 120,
                            "packets_received": 88,
                            "presence_pings": 311,
                            "lookups": 9,
                            "last_packet": time.time() - 3,
                            "last_error": "",
                        },
                    }
                )
                text = tab.dht_state_label.text()
                for value in ("5", "4", "7", "3", "120", "88"):
                    check(f"[{lang}] the summary shows '{value}'", value in text, text)
                check(f"[{lang}] the summary reads as connected",
                      i18n.T("state_connected") in text, text)
                tip = tab.dht_state_label.toolTip()
                check(f"[{lang}] the tooltip carries the running total",
                      "42" in tip, tip)
                check(f"[{lang}] the tooltip carries the announce count",
                      "311" in tip, tip)
                check(f"[{lang}] the tooltip reports a recent packet",
                      i18n.T("conn_dht_age_never") not in tip, tip)

                # A rendezvous that has never spoken to anyone must say so
                # rather than showing a stale or blank age.
                tab.apply_status({"mode": TRANSPORT_DHT, "dht": {"state": "searching"}})
                check(f"[{lang}] an idle rendezvous says no packet yet",
                      i18n.T("conn_dht_age_never") in tab.dht_state_label.toolTip(),
                      tab.dht_state_label.toolTip())
                check(f"[{lang}] a searching rendezvous still renders",
                      bool(tab.dht_state_label.text().strip()), tab.dht_state_label.text())
                tab.deleteLater()
        finally:
            account_mod.USERS_DIR = original_users

    i18n.set_lang("EN")


def test_network_settings_compactness() -> None:
    """The Network tab must be a two-stage flow, not one long flat form.

    Stage one is the method picker: Fi.Net finds people in four mutually
    exclusive ways, and the active choice changes what the rest of the program
    does, so it must never be a value buried in a long settings form.  Stage
    two shows only the controls that belong to the picked method, plus a
    permanent way back to the picker.  This checks that picking each method
    reveals exactly its own controls — no more, no less — and that the way back
    never becomes a one-way door.
    """
    print("\n-- network settings: choose-then-configure --")
    import tempfile
    from pathlib import Path

    from finet.core import account as account_mod
    from finet.ui import i18n
    from finet.ui.network_settings import NetworkSettingsTab

    qt_app()
    original_users = account_mod.USERS_DIR
    with tempfile.TemporaryDirectory() as tmp:
        account_mod.USERS_DIR = Path(tmp)
        try:
            captured: list = []
            for lang in ("RU", "EN"):
                i18n.set_lang(lang)
                account = make_account(f"compact{lang}", lang=lang)
                tab = NetworkSettingsTab(
                    account, "pw", on_transport_changed=lambda m, p, s: captured.append(m)
                )

                # ── stage one: the picker ───────────────────────────────────
                check(f"[{lang}] a fresh account opens the method picker",
                      tab.stack.currentWidget() is tab.chooser)
                check(f"[{lang}] the picker explains itself",
                      bool(tab.choose_title.text().strip())
                      and bool(tab.choose_hint.text().strip()))
                check(f"[{lang}] there is no switch back on the picker itself",
                      tab.switch_button.isHidden())
                check(f"[{lang}] all five connection methods are offered",
                      set(tab.choose_buttons) == {
                          TRANSPORT_AUTO, TRANSPORT_DHT, TRANSPORT_BOOTSTRAP,
                          TRANSPORT_CONNECTIONS, TRANSPORT_SERVER,
                      }, str(sorted(tab.choose_buttons)))
                for mode, button in tab.choose_buttons.items():
                    check(f"[{lang}] the {mode} choice is labelled",
                          bool(button.text().strip()) and f"net_choose_{mode}" not in button.text(),
                          button.text().splitlines()[0])

                # ── stage two: DHT ──────────────────────────────────────────
                tab._choose(TRANSPORT_DHT)
                check(f"[{lang}] choosing DHT opens its settings page",
                      tab.stack.currentWidget() is tab.panel)
                check(f"[{lang}] the switch back appears after a choice",
                      not tab.switch_button.isHidden())
                check(f"[{lang}] DHT shows the DHT controls",
                      not tab.dht_box.isHidden())
                check(f"[{lang}] DHT hides the bootstrap controls",
                      tab.bootstrap_box.isHidden())
                check(f"[{lang}] DHT hides the Fi.Connections controls",
                      tab.connections_box.isHidden())
                check(f"[{lang}] DHT hides the server controls",
                      tab.server_box.isHidden())
                check(f"[{lang}] DHT keeps the relaying switch",
                      not tab.relay_box.isHidden())
                check(f"[{lang}] mainline leaves the router list read-only",
                      not tab.dht_routers.isEnabled())
                check(f"[{lang}] the panel title names the method",
                      tab.title.text() != "net_current"
                      and "DHT" in tab.title.text(), tab.title.text())

                # The summary keeps what the panel is opened for, regardless
                # of the chosen method.
                for attr in ("dht_state_label", "peers_label", "role_label"):
                    widget = getattr(tab, attr, None)
                    check(f"[{lang}] the summary keeps '{attr}'", widget is not None)

                # ── bootstrap ───────────────────────────────────────────────
                tab._choose(TRANSPORT_BOOTSTRAP)
                check(f"[{lang}] bootstrap shows its address box",
                      not tab.bootstrap_box.isHidden() and tab.bootstrap.isEnabled())
                check(f"[{lang}] bootstrap hides the DHT controls",
                      tab.dht_box.isHidden())
                check(f"[{lang}] bootstrap hides the server controls",
                      tab.server_box.isHidden())
                check(f"[{lang}] bootstrap mode persisted",
                      account.transport_mode == TRANSPORT_BOOTSTRAP
                      and account.bootstrap_enabled is True)

                # ── Fi.Connections ──────────────────────────────────────────
                tab._choose(TRANSPORT_CONNECTIONS)
                check(f"[{lang}] Fi.Connections shows its open button",
                      not tab.connections_box.isHidden())
                check(f"[{lang}] Fi.Connections keeps the DHT network choice",
                      not tab.dht_box.isHidden() and tab.dht_network.isEnabled())
                check(f"[{lang}] Fi.Connections hides the bootstrap controls",
                      tab.bootstrap_box.isHidden())
                check(f"[{lang}] choosing Fi.Connections enables its tab",
                      account.connections_tab is True)
                tab.dht_network.setCurrentIndex(tab.dht_network.findData(DHT_NETWORK_CUSTOM))
                check(f"[{lang}] a custom DHT network unlocks the router list",
                      tab.dht_routers.isEnabled())
                tab.dht_network.setCurrentIndex(tab.dht_network.findData(DHT_NETWORK_MAINLINE))

                # ── your own server ─────────────────────────────────────────
                tab._choose(TRANSPORT_SERVER)
                check(f"[{lang}] the server method shows its address box",
                      not tab.server_box.isHidden())
                check(f"[{lang}] the server method hides the DHT controls",
                      tab.dht_box.isHidden())
                check(f"[{lang}] the server method hides the bootstrap controls",
                      tab.bootstrap_box.isHidden())
                check(f"[{lang}] the server method hides the relay switch",
                      tab.relay_box.isHidden())
                check(f"[{lang}] server mode is persisted",
                      account.transport_mode == TRANSPORT_SERVER)
                check(f"[{lang}] the callback saw every chosen method",
                      captured[-4:] == [
                          TRANSPORT_DHT, TRANSPORT_BOOTSTRAP,
                          TRANSPORT_CONNECTIONS, TRANSPORT_SERVER,
                      ], str(captured[-4:]))

                # ── and the way back ────────────────────────────────────────
                tab.show_chooser()
                check(f"[{lang}] the switch returns to the picker",
                      tab.stack.currentWidget() is tab.chooser)
                check(f"[{lang}] the switch hides itself on the picker",
                      tab.switch_button.isHidden())

                # An account that already made its choice must not be asked
                # again; that would turn every launch into a setup wizard.
                done = make_account(f"done{lang}", lang=lang)
                done.network_setup_done = True
                reopened = NetworkSettingsTab(done, "pw")
                check(f"[{lang}] a configured account reopens its panel",
                      reopened.stack.currentWidget() is reopened.panel)
                check(f"[{lang}] a configured account can still switch",
                      not reopened.switch_button.isHidden())
                tab.deleteLater()
                reopened.deleteLater()
        finally:
            account_mod.USERS_DIR = original_users

    i18n.set_lang("EN")


def main() -> int:
    test_transport_scopes()
    test_dht_network_selection()
    test_bootstrap_state()
    test_gossip_priority()
    test_connections_two_nodes()
    test_rendezvous_registration()
    test_heartbeat_survives_a_failed_pass()
    test_dht_reports_progress_during_a_lookup()
    test_dht_presence_visibility()
    test_nat_layer()
    test_node_status_snapshot()
    test_listener_binds_one_port()
    test_announced_port()
    test_account_persistence()
    test_account_file_roundtrip()
    test_thread_status_roundtrip()
    test_relay_role_classification()
    test_relay_settings_surface()
    test_network_settings_compactness()
    test_dht_status_rendering()
    test_relay_carries_hard_nat_clients()
    test_relay_discovery_without_gossip()
    test_relay_key_registered_at_startup()

    print()
    failed = [label for label, passed in checks if not passed]
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    if failed:
        print("FAILED:")
        for label in failed:
            print(f"  - {label}")
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
