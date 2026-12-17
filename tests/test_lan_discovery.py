"""LAN discovery regression checks.

Covers the report "Fi.Net does not show nodes even on the local network while
another Fi.Net is running":
  1. a second instance logged into the SAME account is no longer mistaken for
     ourselves (the old self-filter compared only Fi.linklocal);
  2. our own broadcasts are still ignored, via the per-process instance nonce;
  3. a FINET_DISCOVER probe is answered at the source address we were reached
     on, not at the well-known port another process may own;
  4. two live instances on one machine discover each other over real UDP even
     though only one can bind the discovery port;
  5. peers expire once they stop announcing;
  6. `find_linklocal` still resolves after the keying change;
  7. the periodic NetworkThread poll backfills LAN peers the UI missed;
  8. FinetNode.start() brings LAN discovery up before the STUN/public-IP
     round-trips;
  9. the UDP source address decides where we dial, so a payload claiming
     127.0.0.1 cannot point every receiver at its own loopback.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_lan_discovery.py
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from finet.network import lan as lan_mod  # noqa: E402
from finet.network.lan import LANDiscovery  # noqa: E402

failed = 0


def check(cond: bool, msg: str) -> bool:
    global failed
    if cond:
        print(f"  [ok] {msg}")
    else:
        failed += 1
        print(f"  [FAIL] {msg}")
    return bool(cond)


def wait_for(predicate, timeout: float = 8.0, interval: float = 0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    try:
        return bool(predicate())
    except Exception:
        return False


def free_udp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()
    return port


class Recorder:
    def __init__(self) -> None:
        self.peers = []

    def __call__(self, peer: dict) -> None:
        self.peers.append(dict(peer))


def make(linklocal: str, port: int, udp_port: int, name: str = "node") -> tuple:
    rec = Recorder()
    disc = LANDiscovery(
        linklocal=linklocal,
        nid=f"FN-{linklocal}",
        display_name=name,
        port=port,
        on_peer=rec,
        udp_port=udp_port,
    )
    return disc, rec


# ---------------------------------------------------------------- 1, 2, 3, 6
print("\n[1] announce handling: self-filter, own-instance filter, discover reply")
udp_port = free_udp_port()
disc, rec = make("FL-ALICE", 19700, udp_port, "Alice")

own = json.loads(disc._announce_payload().decode())
disc._handle_udp(json.dumps(own).encode(), ("127.0.0.1", udp_port))
check(not disc.peers, "our own announce is ignored (instance nonce)")

# Same account, different machine → must be listed.
other_machine = dict(own)
other_machine["instance"] = "ffffffffffff"
other_machine["host"] = "10.250.250.50"
other_machine["port"] = 19700
disc._handle_udp(json.dumps(other_machine).encode(), ("10.250.250.50", udp_port))
check(len(rec.peers) == 1, "same Fi.linklocal from another host IS shown (was filtered out)")

# Same account, same machine, second process on another TCP port → must be listed.
second_proc = dict(own)
second_proc["instance"] = "eeeeeeeeeeee"
second_proc["host"] = lan_mod._local_ip()
second_proc["port"] = 19701
disc._handle_udp(json.dumps(second_proc).encode(), (second_proc["host"], udp_port))
check(len(rec.peers) == 2, "second Fi.Net process on the same account IS shown")
check(len(disc.peers) == 2, "peers are keyed by linklocal+endpoint, so both survive")

# A different account entirely.
stranger = dict(own)
stranger.update({"instance": "dddddddddddd", "linklocal": "FL-BOB", "nid": "FN-BOB",
                 "name": "Bob", "host": "10.0.0.7", "port": 19702})
disc._handle_udp(json.dumps(stranger).encode(), ("10.0.0.7", udp_port))
check(len(disc.peers) == 3, "a different account is listed")
check(rec.peers[-1]["mode"] == "locals", "LAN peers carry mode=locals")

check(disc.find_linklocal("FL-BOB") is not None, "find_linklocal resolves after re-keying")
check(disc.find_linklocal("FL-NOPE") is None, "find_linklocal returns None for unknown")

# Malformed input must not raise.
for bad in (b"", b"not json", b"[]", json.dumps({"type": "FINET_ANNOUNCE"}).encode()):
    try:
        disc._handle_udp(bad, ("127.0.0.1", udp_port))
    except Exception as exc:  # pragma: no cover
        check(False, f"malformed announce raises {exc!r}")
        break
else:
    check(True, "malformed announces are ignored without raising")

# FINET_DISCOVER must be answered at the sender's real source port.
sent = []


class FakeSock:
    def sendto(self, payload, addr):
        sent.append((json.loads(payload.decode()), addr))


disc._sock = FakeSock()
disc._handle_udp(json.dumps({"type": "FINET_DISCOVER", "instance": "cccccccccccc"}).encode(),
                 ("10.0.0.9", 51234))
check(len(sent) == 1, "a discover probe is answered")
check(sent[0][1] == ("10.0.0.9", 51234), "answer goes to the sender's source port, not 9401")
sent.clear()
disc._handle_udp(disc._discover_payload(), ("10.0.0.9", 51234))
check(not sent, "our own discover probe is not answered")
disc._sock = None

# ---------------------------------------------------------------- 5
print("\n[2] peer TTL expiry")
disc.PEER_TTL = 0.2
check(len(disc.list_peers()) == 3, "three live peers listed")
time.sleep(0.35)
check(disc.list_peers() == [], "peers that stopped announcing expire")
check(disc.find_linklocal("FL-BOB") is None, "expired peers are not resolvable")
disc.PEER_TTL = 25.0

# ---------------------------------------------------------------- 9
print("\n[2b] the UDP source decides where we dial, not the self-reported host")
spoof_disc, _ = make("FL-CAROL", 19704, free_udp_port(), "Carol")
spoofed = {
    "type": "FINET_ANNOUNCE", "linklocal": "FL-MALLORY", "nid": "FN-MALLORY",
    "name": "Mallory", "port": 19704, "host": "127.0.0.1",
    "udp_port": 9401, "instance": "bbbbbbbbbbbb",
}
spoof_disc._handle_udp(json.dumps(spoofed).encode(), ("10.0.0.9", spoof_disc.udp_port))
mallory = spoof_disc.find_linklocal("FL-MALLORY")
check(mallory is not None, "an announce claiming loopback is still listed")
check(bool(mallory) and mallory["host"] == "10.0.0.9",
      "the announce is re-hosted to the address it actually came from")
check(bool(mallory) and mallory["host"] != "127.0.0.1",
      "a loopback host in the payload cannot make us dial ourselves")

# ---------------------------------------------------------------- 4
print("\n[3] two live instances on one machine discover each other")
shared_udp = free_udp_port()
a_disc, a_rec = make("FL-LIVE-A", 19710, shared_udp, "LiveA")
b_disc, b_rec = make("FL-LIVE-B", 19711, shared_udp, "LiveB")
a_disc.start()
b_disc.start()
try:
    check(a_disc._bound_udp_port == shared_udp, "first instance owns the discovery port")
    ok = wait_for(lambda: a_disc.peers and b_disc.peers, timeout=12.0)
    check(ok, "both running instances see each other over real UDP")
    if ok:
        a_seen = {p["linklocal"] for p in a_disc.list_peers()}
        b_seen = {p["linklocal"] for p in b_disc.list_peers()}
        check("FL-LIVE-B" in a_seen, "A listed B")
        check("FL-LIVE-A" in b_seen, "B listed A")
        check(a_rec.peers and b_rec.peers, "on_peer fired on both sides (push path)")
        b_peer = next(p for p in a_disc.list_peers() if p["linklocal"] == "FL-LIVE-B")
        check(int(b_peer["port"]) == 19711, "A learned B's real TCP port")
        check(bool(b_peer["host"]), "A learned a reachable host for B")
finally:
    a_disc.stop()
    b_disc.stop()

print("\n[4] same-account second instance is discovered live")
same_udp = free_udp_port()
c_disc, c_rec = make("FL-SAME", 19712, same_udp, "Same-1")
d_disc, d_rec = make("FL-SAME", 19713, same_udp, "Same-2")
c_disc.start()
d_disc.start()
try:
    ok = wait_for(lambda: c_disc.peers and d_disc.peers, timeout=12.0)
    check(ok, "two Fi.Net processes on ONE account see each other (the reported bug)")
    if ok:
        check(any(int(p["port"]) == 19713 for p in c_disc.list_peers()),
              "C sees D's listener, not its own")
        check(all(p["host"] for p in d_disc.list_peers()), "D has a diallable host for C")
finally:
    c_disc.stop()
    d_disc.stop()

# ---------------------------------------------------------------- 7
print("\n[5] NetworkThread periodic LAN poll backfills missed peers")
from finet.network import thread as thread_mod  # noqa: E402


class FakeNode:
    def __init__(self, peers):
        self._peers = peers

    def list_lan_peers(self):
        return list(self._peers)


class FakeThread:
    """Borrows the real _emit_lan_peers without constructing a QThread."""

    _emit_lan_peers = thread_mod.NetworkThread._emit_lan_peers

    def __init__(self, node):
        self.node = node
        self._lan_emitted = set()
        self.emitted = []

    class _Sig:
        def __init__(self, owner):
            self.owner = owner

        def emit(self, peer):
            self.owner.emitted.append(peer)

    @property
    def peer_found(self):
        if not hasattr(self, "_pf"):
            self._pf = FakeThread._Sig(self)
        return self._pf


peer_x = {"linklocal": "FL-X", "host": "10.1.1.1", "port": 19720, "mode": "locals",
          "peer_key": "FL-X|10.1.1.1:19720", "name": "X"}
node = FakeNode([peer_x])
ft = FakeThread(node)
ft._emit_lan_peers()
check(len(ft.emitted) == 1, "an unseen LAN peer is re-announced to the UI")
ft._emit_lan_peers()
check(len(ft.emitted) == 1, "the same LAN peer is not re-announced twice")
node._peers.append({"linklocal": "FL-Y", "host": "10.1.1.2", "port": 19721, "mode": "locals",
                    "peer_key": "FL-Y|10.1.1.2:19721", "name": "Y"})
ft._emit_lan_peers()
check(len(ft.emitted) == 2, "a newly appeared LAN peer is announced on the next poll")

ft2 = FakeThread(node)
ft2._on_node_peer = types.MethodType(thread_mod.NetworkThread._on_node_peer, ft2)
ft2.peer_found  # build signal
ft2._on_node_peer(peer_x)
check(ft2._lan_emitted == {"FL-X|10.1.1.1:19720"}, "pushed LAN peers are marked as announced")
ft2._emit_lan_peers()
check([p["peer_key"] for p in ft2.emitted] == ["FL-X|10.1.1.1:19720", "FL-Y|10.1.1.2:19721"],
      "the poll does not duplicate a peer the push path already sent")

ft3 = FakeThread(None)
ft3._emit_lan_peers()
check(ft3.emitted == [], "poll without a node is a no-op")


class ExplodingNode:
    def list_lan_peers(self):
        raise RuntimeError("boom")


ft4 = FakeThread(ExplodingNode())
try:
    ft4._emit_lan_peers()
    check(True, "a failing LAN poll is contained")
except Exception as exc:  # pragma: no cover
    check(False, f"LAN poll raised {exc!r}")

# ---------------------------------------------------------------- 8
print("\n[6] FinetNode.start() order: LAN discovery before STUN/public IP")
import inspect  # noqa: E402
from finet.network import node as node_mod  # noqa: E402

src = inspect.getsource(node_mod.FinetNode.start)
bind_at = src.index("_bind_server()")
lan_at = src.index("_start_lan_discovery()")
stun_at = src.index("_discover_stun_mapping()")
ip_at = src.index("_get_public_ip()")
check(bind_at < lan_at, "TCP bind happens before LAN discovery starts")
check(lan_at < stun_at, "LAN discovery starts before the STUN round-trip")
check(lan_at < ip_at, "LAN discovery starts before the public-IP HTTP lookup")
check(hasattr(node_mod.FinetNode, "_start_lan_discovery"), "_start_lan_discovery exists")

print("\n[7] _start_lan_discovery is restart-safe and error-proof")


class FakeAccount:
    linklocal = "FL-FAKE"
    nid = "FN-FAKE"
    name = "Fake"


host = types.SimpleNamespace(_lan=None, account=FakeAccount(), port=19730,
                             _on_lan_peer=lambda peer: None)
start_calls = []
stop_calls = []


class FakeLan:
    def __init__(self, **kw):
        self.kw = kw

    def start(self):
        start_calls.append(self.kw)

    def stop(self):
        stop_calls.append(self)


orig = node_mod.LANDiscovery
node_mod.LANDiscovery = FakeLan
try:
    node_mod.FinetNode._start_lan_discovery(host)
    check(len(start_calls) == 1, "LAN discovery is constructed and started")
    check(start_calls[0]["port"] == 19730, "the bound TCP port is advertised")
    # The suite runs on its own UDP port so it never announces itself into a
    # real Fi.Net window; the node must use the same port the config reports.
    import finet.core.config as cfg_mod  # noqa: E402
    check(start_calls[0]["udp_port"] == cfg_mod.lan_udp_port(),
          f"LAN discovery uses the configured UDP port "
          f"({start_calls[0]['udp_port']} vs {cfg_mod.lan_udp_port()})")
    saved_port = os.environ.get("FINET_LAN_UDP_PORT")
    try:
        os.environ["FINET_LAN_UDP_PORT"] = "not-a-port"
        check("a malformed override falls back to the production port",
              cfg_mod.lan_udp_port() == cfg_mod.DEFAULT_UDP_DISCOVERY_PORT)
        os.environ["FINET_LAN_UDP_PORT"] = "70000"
        check("an out-of-range override is ignored",
              cfg_mod.lan_udp_port() == cfg_mod.DEFAULT_UDP_DISCOVERY_PORT)
    finally:
        if saved_port is None:
            os.environ.pop("FINET_LAN_UDP_PORT", None)
        else:
            os.environ["FINET_LAN_UDP_PORT"] = saved_port
    node_mod.FinetNode._start_lan_discovery(host)
    check(len(stop_calls) == 1, "restarting stops the previous instance")
    check(len(start_calls) == 2, "restarting builds a fresh instance")

    def boom(**kw):
        raise OSError("no sockets for you")

    node_mod.LANDiscovery = boom
    host2 = types.SimpleNamespace(_lan=None, account=FakeAccount(), port=19731,
                                  _on_lan_peer=lambda peer: None)
    node_mod.FinetNode._start_lan_discovery(host2)
    check(host2._lan is None, "a LAN failure does not break node startup")
finally:
    node_mod.LANDiscovery = orig

# list_lan_peers must survive a broken LANDiscovery object.
node_stub = types.SimpleNamespace(_lan=types.SimpleNamespace(
    list_peers=lambda: (_ for _ in ()).throw(RuntimeError("x")),
    peers={"k": {"linklocal": "FL-K"}},
))
check(node_mod.FinetNode.list_lan_peers(node_stub) == [{"linklocal": "FL-K"}],
      "list_lan_peers falls back to the raw dict")
node_stub2 = types.SimpleNamespace(_lan=None)
check(node_mod.FinetNode.list_lan_peers(node_stub2) == [], "list_lan_peers without LAN is empty")

print()
if failed:
    print(f"RESULT: FAIL ({failed} checks failed)")
    sys.exit(1)
print("RESULT: PASS")
sys.exit(0)
