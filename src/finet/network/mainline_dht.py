"""Serverless worldwide rendezvous via the public Mainline (BitTorrent) DHT.

Fi.Net has no central directory, so two users on different networks could never
find each other: the in-memory :class:`~finet.network.dht.DHTStore` only knows
peers it is already connected to. This module fixes that without requiring the
user to run any extra program or server — it reuses the existing public
Mainline DHT swarm as a *rendezvous*:

* every Fi.Net node announces its reachable TCP port under a few well-known
  infohashes (global mesh, per Fi.nID, per Fi.Server);
* every node periodically looks those infohashes up and receives the public
  ``IPv4:port`` of all other announcing Fi.Net nodes;
* the asyncio node dials those addresses, the mesh forms, and the existing
  gossip/DHT layers then deliver BayEvery worldwide and route t2t by Fi.nID.

Pure standard library (socket / hashlib / struct / random / threading). The
client runs its own UDP socket on a background daemon thread and hands
discovered peers back through a callback, so it never blocks the event loop.

Honest limitation (physics, not code): the DHT returns a peer's public IPv4 as
seen by the swarm plus the port it announced. Reaching that endpoint still
requires it to be routable — global IPv6, a port-forward, or a full-cone NAT.
Two peers both hidden behind symmetric NAT cannot accept inbound TCP without a
relay/hole-punch; discovery succeeds but the dial fails. Nothing "without extra
programs" can change that.
"""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import random
import secrets
import socket
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("finet.mainline_dht")


def _disable_udp_connreset(sock: socket.socket) -> None:
    """Ignore ICMP Port Unreachable (WSAECONNRESET) on shared UDP sockets on Windows."""
    if sys.platform == "win32" and hasattr(socket, "SIO_UDP_CONNRESET"):
        try:
            sock.ioctl(socket.SIO_UDP_CONNRESET, False)
        except OSError:
            pass

# Well-known public Mainline DHT bootstrap routers.
# ``router.bitcomet.com`` used to be in this list but stopped resolving, and a
# dead seed costs one resolver timeout on every start-up, so it is gone.
DEFAULT_BOOTSTRAP: List[Tuple[str, int]] = [
    ("router.bittorrent.com", 6881),
    ("router.utorrent.com", 6881),
    ("dht.transmissionbt.com", 6881),
    ("dht.libtorrent.org", 25401),
    ("router.bitfred.com", 6881),
]


# ── infohash keys ────────────────────────────────────────────────────────────
FINET_CHANNEL = "finet.mesh.rendezvous.v1"
FINET_CHANNEL_ID = "FINET-1"


def mesh_infohash() -> bytes:
    """Single global key: every Fi.Net node announces/looks up here."""
    return hashlib.sha1(FINET_CHANNEL.encode("utf-8")).digest()


def nid_infohash(nid: str) -> bytes:
    """Per Fi.nID key for direct t2t (Fin.ID) discovery."""
    return hashlib.sha1(b"finet.nid." + (nid or "").encode("utf-8")).digest()


def server_infohash(server_id: str) -> bytes:
    """Per Fi.Server key so FMS clients can find a NAT'd host."""
    return hashlib.sha1(b"finet.server." + (server_id or "").encode("utf-8")).digest()


def network_infohash(net_id: str) -> bytes:
    """Per Fi.Connections network key so members of one virtual p2p network
    (identified by its Network ID) announce and discover each other worldwide."""
    return hashlib.sha1(b"finet.net." + (net_id or "").encode("utf-8")).digest()


def bootstrap_infohash(fingerprint: str) -> bytes:
    """Key shared by every Fi.Net node configured with the same bootstrap.

    Two users who point Fi.Net at the same bootstrap server can find each other
    here even when neither runs the global mesh, which is what makes the
    "how many people use this bootstrap" counter meaningful.
    """
    return hashlib.sha1(b"finet.bootstrap." + (fingerprint or "").encode("utf-8")).digest()


def relay_infohash() -> bytes:
    """Single global key under which reachable nodes offer themselves as relays.

    This exists to break a deadlock.  A node behind hard NAT cannot accept an
    inbound connection, so it cannot receive gossip — and gossip is the only
    way relay records (``/finet/relay/<nid>``) travel.  It therefore had no way
    of ever learning that a relay existed, which is why two users behind
    ordinary home routers could see each other's names in the DHT and still
    never exchange a message.

    Announcing relays under their own infohash puts them in the DHT's *peer
    list* instead, which any node can look up without knowing anybody at all.
    """
    return hashlib.sha1(b"finet.relay.v1").digest()


def bootstrap_key(fingerprint: str, nid: str) -> str:
    """Record key holding one node's presence under a bootstrap fingerprint."""
    return f"/finet/bs/{fingerprint}/{nid}"


# ── bencode (BEP 3) ──────────────────────────────────────────────────────────
def bencode(obj) -> bytes:
    if isinstance(obj, bool):
        return b"i" + (b"1" if obj else b"0") + b"e"
    if isinstance(obj, int):
        return b"i" + str(obj).encode("ascii") + b"e"
    if isinstance(obj, bytes):
        return str(len(obj)).encode("ascii") + b":" + obj
    if isinstance(obj, str):
        raw = obj.encode("utf-8")
        return str(len(raw)).encode("ascii") + b":" + raw
    if isinstance(obj, (list, tuple)):
        return b"l" + b"".join(bencode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        items = sorted(
            obj.items(),
            key=lambda kv: kv[0] if isinstance(kv[0], bytes) else str(kv[0]).encode("utf-8"),
        )
        out = bytearray(b"d")
        for key, value in items:
            raw_key = key if isinstance(key, bytes) else str(key).encode("utf-8")
            out += bencode(raw_key) + bencode(value)
        out += b"e"
        return bytes(out)
    raise TypeError(f"cannot bencode {type(obj)!r}")


_MAX_BENCODE_DEPTH = 24


def _bdecode(data: bytes, i: int, _depth: int = 0):
    if _depth > _MAX_BENCODE_DEPTH:
        raise ValueError("bencode nesting too deep")
    if i >= len(data):
        raise ValueError("truncated bencode")
    char = data[i : i + 1]
    if char == b"i":
        end = data.find(b"e", i)
        if end < 0:
            raise ValueError("truncated bencode integer")
        return int(data[i + 1 : end]), end + 1
    if char == b"l":
        i += 1
        out: List = []
        while data[i : i + 1] != b"e":
            value, i = _bdecode(data, i, _depth + 1)
            out.append(value)
        return out, i + 1
    if char == b"d":
        i += 1
        out_map: Dict = {}
        while data[i : i + 1] != b"e":
            key, i = _bdecode(data, i, _depth + 1)
            value, i = _bdecode(data, i, _depth + 1)
            out_map[key] = value
        return out_map, i + 1
    if char.isdigit():
        colon = data.find(b":", i)
        if colon < 0:
            raise ValueError("truncated bencode string")
        length = int(data[i:colon])
        start = colon + 1
        if length < 0 or start + length > len(data):
            raise ValueError("bencode string overruns buffer")
        return data[start : start + length], start + length
    raise ValueError(f"invalid bencode marker at {i}: {char!r}")


def bdecode(data: bytes):
    obj, _ = _bdecode(data, 0)
    return obj


# ── compact wire formats (BEP 5) ─────────────────────────────────────────────
def _decode_nodes(blob: bytes) -> List[Tuple[bytes, str, int]]:
    """Compact node info: 20-byte id + 4-byte IPv4 + 2-byte port (26 each)."""
    out: List[Tuple[bytes, str, int]] = []
    if not isinstance(blob, (bytes, bytearray)):
        return out
    for offset in range(0, len(blob) - 25, 26):
        chunk = blob[offset : offset + 26]
        node_id = bytes(chunk[:20])
        try:
            ip = socket.inet_ntoa(bytes(chunk[20:24]))
        except OSError:
            continue
        port = struct.unpack("!H", bytes(chunk[24:26]))[0]
        if port:
            out.append((node_id, ip, port))
    return out


def _decode_peer(value: bytes) -> Optional[Tuple[str, int]]:
    """Compact peer info: 4-byte IPv4 + 2-byte port (6 bytes)."""
    if isinstance(value, (bytes, bytearray)) and len(value) == 6:
        try:
            ip = socket.inet_ntoa(bytes(value[:4]))
        except OSError:
            return None
        port = struct.unpack("!H", bytes(value[4:6]))[0]
        if port:
            return (ip, port)
    return None


def _xor_distance(a: bytes, b: bytes) -> int:
    return int.from_bytes(a, "big") ^ int.from_bytes(b, "big")


# ── BEP 42 node ids ─────────────────────────────────────────────────────────

_CRC32C_TABLE: List[int] = []
for _i in range(256):
    _crc = _i
    for _ in range(8):
        _crc = (_crc >> 1) ^ (0x82F63B78 if _crc & 1 else 0)
    _CRC32C_TABLE.append(_crc)


def _crc32c(data: bytes) -> int:
    """CRC-32C (Castagnoli) — the checksum BEP 42 derives node ids with."""
    crc = 0xFFFFFFFF
    for byte in data:
        crc = _CRC32C_TABLE[(crc ^ byte) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def bep42_node_id(ip: str, r: Optional[int] = None) -> Optional[bytes]:
    """A BEP 42 compliant node id for the IPv4 address ``ip``.

    Follows the reference implementation (libtorrent ``generate_id_impl``):
    mask the address, fold a 3-bit random ``r`` into its first byte, take the
    first 21 bits of the CRC32C of those four bytes, fill the rest with random
    bytes and store ``r`` in the last byte so a verifier can recompute the
    hash.  ``None`` when the address is not IPv4.
    """
    try:
        packed = socket.inet_pton(socket.AF_INET, str(ip or ""))
    except OSError:
        return None
    r = secrets.randbelow(8) if r is None else int(r) & 7
    masked = bytearray(packed)
    masked[0] = (masked[0] & 0x03) | (r << 5)
    masked[1] &= 0x0F
    masked[2] &= 0x3F
    c = _crc32c(bytes(masked))
    nid = bytearray(secrets.token_bytes(20))
    nid[0] = (c >> 24) & 0xFF
    nid[1] = (c >> 16) & 0xFF
    nid[2] = ((c >> 8) & 0xF8) | secrets.randbelow(8)
    nid[19] = r
    return bytes(nid)


def verify_node_id(nid: bytes, ip: str) -> bool:
    """Whether ``nid`` satisfies BEP 42 for the IPv4 address ``ip``.

    Local/private sources are exempt, exactly as the reference clients do it:
    a LAN neighbour's address cannot be the one the id was minted for.
    """
    try:
        packed = socket.inet_pton(socket.AF_INET, str(ip or ""))
    except OSError:
        return False
    if not nid or len(nid) != 20:
        return False
    if ip.startswith("10.") or ip.startswith("192.168.") or ip.startswith("127."):
        return True
    if ip.startswith("172."):
        try:
            if 16 <= int(ip.split(".")[1]) <= 31:
                return True
        except (ValueError, IndexError):
            pass
    r = nid[19] & 7
    masked = bytearray(packed)
    masked[0] = (masked[0] & 0x03) | (r << 5)
    masked[1] &= 0x0F
    masked[2] &= 0x3F
    c = _crc32c(bytes(masked))
    return (
        nid[0] == ((c >> 24) & 0xFF)
        and nid[1] == ((c >> 16) & 0xFF)
        and (nid[2] & 0xF8) == ((c >> 8) & 0xF8)
    )


class MainlineRendezvous:
    """Announce/lookup Fi.Net reachability on the public Mainline DHT."""

    FINET_PEER_TTL = 120.0

    def __init__(
        self,
        on_peers: Callable[[List[Tuple[str, int]], bytes], None],
        node_id: Optional[bytes] = None,
        timeout: float = 1.5,
        interval: float = 240.0,
        own_endpoints: Optional[Callable[[], List[Tuple[str, int]]]] = None,
    ):
        self.on_peers = on_peers
        self._own_endpoints = own_endpoints
        self.node_id = node_id or secrets.token_bytes(20)
        self._id_locked = node_id is not None
        self._id_ip = ""
        self._id_minted_at: float = 0.0
        self.timeout = timeout
        self.interval = interval
        self.first_pass_delay = 2.0
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._lock = threading.RLock()
        self._registered: Dict[bytes, int] = {}
        self._seeds: List[Tuple[str, int]] = []
        self._good_nodes: List[Tuple[str, int]] = []
        self._finet_peers: Dict[Tuple[str, int], float] = {}
        self._observed_ips: List[str] = []
        self.presence_window = (0.25, 0.75)
        self._next_presence = 0.0
        self._presence_thread: Optional[threading.Thread] = None
        self._presence_stop = threading.Event()
        self._wake = threading.Event()
        self._routers: List[str] = []
        self._due: Dict[bytes, float] = {}
        self._auto = False
        self._preferred_seed: Optional[Tuple[str, int]] = None
        self._stats: Dict[str, object] = {
            "state": "stopped",
            "seeds": 0,
            "responding_nodes": 0,
            "peers_found": 0,
            "lookups": 0,
            "keys": 0,
            "last_lookup": 0.0,
            "last_peers": 0,
            "last_error": "",
            "routers": [],
            "network": "mainline",
            "auto": False,
            "auto_best": "",
            "auto_probes": {},
            # ── Fi.Net presence ────────────────────────────────────────────
            "packets_sent": 0,
            "packets_received": 0,
            "finet_peers": 0,
            "finet_peers_recent": 0,
            "presence_pings": 0,
            "last_packet": 0.0,
        }

    # ── public API ───────────────────────────────────────────────────────────
    def register(self, infohash: bytes, tcp_port: int = 0) -> None:
        """Keep announcing/looking up ``infohash``.

        A ``tcp_port`` of 0 means *look up only*.  That is what a node which
        cannot accept inbound connections wants: it still needs to see who is
        advertising under the key, but announcing would add an unreachable
        entry to the DHT's peer list and waste everybody's dial timeout.
        """
        with self._lock:
            is_new = infohash not in self._registered
            self._registered[infohash] = int(tcp_port)
            if is_new:
                self._due[infohash] = 0.0
        if is_new:
            self._wake.set()

    def unregister(self, infohash: bytes) -> None:
        with self._lock:
            self._registered.pop(infohash, None)
            self._due.pop(infohash, None)

    def set_routers(self, routers: Optional[List[str]] = None, network: str = "") -> None:
        """Point the client at a different DHT network and re-resolve.

        ``routers`` entries are ``host`` or ``host:port``; an empty list falls
        back to the well-known public routers.
        """
        with self._lock:
            self._routers = [str(r).strip() for r in (routers or []) if str(r).strip()]
            self._stats["routers"] = list(self._routers)
            self._stats["network"] = network or ("mainline" if not self._routers else "custom")
            self._seeds = []
            for infohash in self._registered:
                self._due[infohash] = 0.0
        self._wake.set()

    def set_auto(self, enabled: bool) -> None:
        """Enable or disable automatic fastest-router selection.

        The node calls this when the user picks «Автоматическое определение».
        It changes only which seed is contacted first; the discovery keys and
        scope are exactly those of the regular DHT mode.
        """
        with self._lock:
            self._auto = bool(enabled)
            self._stats["auto"] = self._auto
            if not self._auto:
                self._preferred_seed = None
        self._wake.set()

    def select_best_router(self, timeout: float = 1.2) -> str:
        """Measure every seed and make the fastest one the preferred router.

        Returns the winning ``ip:port`` (empty when nothing answered).  Safe to
        call from a background thread: it uses its own UDP socket and only
        touches shared state under the lock, so the main loop keeps working
        while the probes are in flight.
        """
        with self._lock:
            seeds = list(self._seeds)
        if not seeds:
            self._resolve_seeds()
            with self._lock:
                seeds = list(self._seeds)
        if not seeds:
            with self._lock:
                self._stats["auto_best"] = ""
                self._stats["auto_probes"] = {}
            return ""
        probes = self._probe_routers(seeds, timeout)
        best = min(probes, key=lambda label: probes[label]) if probes else ""
        with self._lock:
            self._stats["auto_best"] = best
            self._stats["auto_probes"] = dict(probes)
            if best:
                for endpoint in seeds:
                    if f"{endpoint[0]}:{endpoint[1]}" == best:
                        self._preferred_seed = endpoint
                        self._seeds = [endpoint] + [s for s in self._seeds if s != endpoint]
                        break
        self._wake.set()
        return best

    def _probe_routers(
        self, seeds: List[Tuple[str, int]], timeout: float
    ) -> Dict[str, float]:
        """Send one ``ping`` to every seed and return answered RTTs in ms.

        All pings go out before the first reply is read, and replies are
        matched by transaction id, so the measurement is a real round trip per
        router rather than a queue of sequential timeouts.  A router that does
        not answer simply does not appear in the result.
        """
        probes: Dict[str, float] = {}
        pending: Dict[bytes, Tuple[str, float]] = {}
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _disable_udp_connreset(sock)
        try:
            try:
                sock.bind(("0.0.0.0", 0))
            except OSError:
                pass
            for ip, port in seeds[:16]:
                tid = secrets.token_bytes(2)
                message = {
                    b"t": tid,
                    b"y": b"q",
                    b"q": b"ping",
                    b"a": {b"id": self.node_id},
                }
                try:
                    sock.sendto(bencode(message), (ip, port))
                except OSError:
                    continue
                pending[tid] = (f"{ip}:{port}", time.monotonic())
            deadline = time.monotonic() + max(0.1, float(timeout))
            while pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    sock.settimeout(remaining)
                    data, _addr = sock.recvfrom(4096)
                except (socket.timeout, OSError):
                    break
                try:
                    response = bdecode(data)
                except Exception:
                    continue
                if not isinstance(response, dict) or response.get(b"y") != b"r":
                    continue
                entry = pending.pop(response.get(b"t"), None)
                if entry is None:
                    continue
                label, started = entry
                probes[label] = round((time.monotonic() - started) * 1000.0, 1)
        finally:
            try:
                sock.close()
            except OSError:
                pass
        return probes

    def status(self) -> Dict[str, object]:
        """Snapshot for the UI: connection state and discovery counters."""
        with self._lock:
            snapshot = dict(self._stats)
            snapshot["keys"] = len(self._registered)
            snapshot["routers"] = list(self._routers)
            snapshot["finet_peers"] = len(self._finet_peers)
            snapshot["finet_peers_recent"] = self._finet_peers_recent()
        snapshot["running"] = self._running
        snapshot["seeds"] = len(self._seeds)
        return snapshot

    def finet_peer_count(self, recent: bool = False) -> int:
        """How many distinct Fi.Net nodes the DHT has shown us.

        With ``recent`` only nodes seen within :attr:`FINET_PEER_TTL` count.
        """
        with self._lock:
            return self._finet_peers_recent() if recent else len(self._finet_peers)

    def force_lookup(self) -> None:
        """Ask the loop to run a full sweep now."""
        with self._lock:
            for infohash in self._registered:
                self._due[infohash] = 0.0
        self._wake.set()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="finet-rendezvous", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self._presence_stop.set()
        self._wake.set()
        sock, self._sock = self._sock, None
        try:
            if sock:
                sock.close()
        except Exception:
            pass
        thread, self._thread = self._thread, None
        if thread and thread.is_alive():
            thread.join(timeout=2.0)
        with self._lock:
            self._stats["state"] = "stopped"

    # ── internals ────────────────────────────────────────────────────────────
    def _ensure_socket(self) -> socket.socket:
        if self._sock:
            return self._sock
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _disable_udp_connreset(sock)
        try:
            sock.bind(("0.0.0.0", 0))
        except OSError:
            pass
        sock.settimeout(self.timeout)
        self._sock = sock
        return sock

    @staticmethod
    def _parse_router(item: str) -> Optional[Tuple[str, int]]:
        """``host``, ``host:port`` or ``host:port:udp`` -> ``(host, port)``."""
        text = (item or "").strip()
        if not text:
            return None
        text = text.split("#", 1)[0].strip()
        for prefix in ("udp://", "tcp://", "http://", "https://"):
            if text.lower().startswith(prefix):
                text = text[len(prefix):]
        if text.startswith("[") and "]:" in text:
            host, port_s = text[1:].rsplit("]:", 1)
        elif text.count(":") >= 1:
            host, port_s = text.rsplit(":", 1)
        else:
            host, port_s = text, "6881"
        host = host.strip()
        try:
            port = int(port_s.split(":")[0])
        except (TypeError, ValueError):
            port = 6881
        return (host, port) if host else None

    def _resolve_seeds(self) -> None:
        """Resolve the configured DHT routers to IPv4 endpoints."""
        with self._lock:
            configured = list(self._routers)
        if configured:
            hosts: List[Tuple[str, int]] = []
            for item in configured:
                parsed = self._parse_router(item)
                if parsed:
                    hosts.append(parsed)
        else:
            env = os.environ.get("FINET_DHT_BOOTSTRAP", "").strip()
            if env:
                hosts = []
                for item in env.replace(";", ",").split(","):
                    parsed = self._parse_router(item)
                    if parsed:
                        hosts.append(parsed)
            else:
                hosts = list(DEFAULT_BOOTSTRAP)
        seeds: List[Tuple[str, int]] = []

        def resolve(entry: Tuple[str, int]) -> List[Tuple[str, int]]:
            host, port = entry
            try:
                infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)
            except Exception:
                return []
            return [(info[4][0], port) for info in infos]

        if hosts:
            with ThreadPoolExecutor(max_workers=min(8, len(hosts))) as pool:
                for resolved in pool.map(resolve, hosts):
                    for endpoint in resolved:
                        if endpoint not in seeds:
                            seeds.append(endpoint)
        preferred = self._preferred_seed
        if preferred and preferred in seeds:
            seeds = [preferred] + [endpoint for endpoint in seeds if endpoint != preferred]
        with self._lock:
            self._seeds = seeds
            self._stats["seeds"] = len(seeds)

    def _rpc(self, sock: socket.socket, ip: str, port: int, method: str, args: Dict[bytes, object]) -> Optional[Dict]:
        tid = secrets.token_bytes(2)
        message = {b"t": tid, b"y": b"q", b"q": method.encode("ascii"), b"a": args}
        try:
            sock.sendto(bencode(message), (ip, port))
        except Exception:
            return None
        with self._lock:
            self._stats["packets_sent"] = int(self._stats["packets_sent"]) + 1
            self._stats["last_packet"] = time.time()
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                sock.settimeout(remaining)
                data, _addr = sock.recvfrom(4096)
            except socket.timeout:
                return None
            except ConnectionResetError:
                continue
            except Exception:
                return None
            try:
                resp = bdecode(data)
            except Exception:
                continue
            if not isinstance(resp, dict):
                continue
            if resp.get(b"y") == b"r":
                with self._lock:
                    self._stats["packets_received"] = int(self._stats["packets_received"]) + 1
                    self._stats["last_packet"] = time.time()
                if resp.get(b"t") == tid:
                    with self._lock:
                        self._remember_good_node(ip, port)
                        self._note_observed_ip(resp)
                        self._note_observed_ip(resp.get(b"r") or {})
                    return resp
                continue
            if resp.get(b"t") != tid:
                continue
            if resp.get(b"y") == b"e":
                return None
        return None

    def _rpc_batch(
        self,
        sock: Optional[socket.socket],
        requests: List[Tuple[str, int, str, Dict[bytes, object]]],
        timeout: Optional[float] = None,
        on_reply: Optional[Callable[[int, Dict], None]] = None,
    ) -> Dict[int, Dict]:
        """Send multiple DHT RPCs concurrently and match replies by tid."""
        if not requests:
            return {}
        # Respect monkeypatched self._rpc in tests (or calls with sock=None).
        if sock is None or getattr(self._rpc, "__func__", None) is not MainlineRendezvous._rpc:
            res: Dict[int, Dict] = {}
            for idx, (ip, port, method, args) in enumerate(requests):
                if not self._running:
                    break
                ans = self._rpc(sock, ip, port, method, args)
                if ans:
                    res[idx] = ans
                    if on_reply is not None:
                        on_reply(idx, ans)
            return res
        pending: Dict[bytes, Tuple[int, str, int]] = {}
        results: Dict[int, Dict] = {}
        for idx, (ip, port, method, args) in enumerate(requests):
            if not self._running:
                break
            tid = secrets.token_bytes(2)
            while tid in pending:
                tid = secrets.token_bytes(2)
            message = {b"t": tid, b"y": b"q", b"q": method.encode("ascii"), b"a": args}
            try:
                sock.sendto(bencode(message), (ip, port))
            except Exception:
                continue
            pending[tid] = (idx, ip, port)
            with self._lock:
                self._stats["packets_sent"] = int(self._stats["packets_sent"]) + 1
                self._stats["last_packet"] = time.time()

        wait = self.timeout if timeout is None else max(0.1, float(timeout))
        deadline = time.monotonic() + wait
        while pending and self._running:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                sock.settimeout(remaining)
                data, _addr = sock.recvfrom(4096)
            except socket.timeout:
                break
            except ConnectionResetError:
                continue
            except Exception:
                break
            try:
                resp = bdecode(data)
            except Exception:
                continue
            if not isinstance(resp, dict):
                continue
            kind = resp.get(b"y")
            if kind == b"r":
                with self._lock:
                    self._stats["packets_received"] = int(self._stats["packets_received"]) + 1
                    self._stats["last_packet"] = time.time()
                rtid = resp.get(b"t")
                entry = pending.pop(rtid, None) if isinstance(rtid, bytes) else None
                if entry is not None:
                    idx, ip, port = entry
                    with self._lock:
                        self._remember_good_node(ip, port)
                        self._note_observed_ip(resp)
                        self._note_observed_ip(resp.get(b"r") or {})
                    results[idx] = resp
                    if on_reply is not None:
                        on_reply(idx, resp)
            elif kind == b"e":
                rtid = resp.get(b"t")
                if isinstance(rtid, bytes):
                    pending.pop(rtid, None)
        return results

    def _remember_good_node(self, ip: str, port: int) -> None:
        """Keep a short pool of nodes that answer, for the presence ping.

        Caller holds the lock.  Bounded, and refreshed rather than appended, so
        a node that has gone away ages out instead of being retried forever.
        """
        node = (ip, int(port))
        try:
            self._good_nodes.remove(node)
        except ValueError:
            pass
        self._good_nodes.append(node)
        del self._good_nodes[:-32]

    def _note_observed_ip(self, body: Dict) -> None:
        """Remember the external address a router sees us at (BEP 42 ``ip``).

        Caller holds the lock.  Only the address is kept: the port inside the
        field is our UDP source port, not the TCP port we announce, so it is
        useless for matching our own announcement.  Bounded and refreshed like
        the good-node pool, so a changed public address replaces the old one
        instead of accumulating.
        """
        raw = body.get(b"ip")
        if not isinstance(raw, bytes):
            return
        try:
            if len(raw) == 6:
                host = socket.inet_ntop(socket.AF_INET, raw[:4])
            elif len(raw) == 18:
                host = socket.inet_ntop(socket.AF_INET6, raw[:16])
            else:
                return
        except (OSError, ValueError):
            return
        if host in self._observed_ips:
            self._observed_ips.remove(host)
        self._observed_ips.append(host)
        del self._observed_ips[:-8]
        self._maybe_adopt_ip(host)

    def _maybe_adopt_ip(self, ip: str) -> None:
        """Re-mint the node id under BEP 42 once our external IP is known.

        Strict nodes drop queries whose id is not derived from the sender's
        address, so a random id gets no tokens, cannot announce, and nobody
        can find us.  The id is re-minted when the address appears and again
        when it changes (a DHCP move, a new VPN), which invalidates nothing:
        the DHT only cares that each query carries a valid id for its source.
        """
        if self._id_locked or not ip or ip == self._id_ip:
            return
        if self._id_ip and time.monotonic() - self._id_minted_at < 60.0:
            try:
                prev_ip = ipaddress.ip_address(self._id_ip)
                cur_ip = ipaddress.ip_address(ip)
                if (
                    isinstance(prev_ip, ipaddress.IPv4Address)
                    and isinstance(cur_ip, ipaddress.IPv4Address)
                    and prev_ip.packed[:2] == cur_ip.packed[:2]
                ):
                    return
            except ValueError:
                pass
        if verify_node_id(self.node_id, ip):
            self._id_ip = ip
            self._id_minted_at = time.monotonic()
            return
        nid = bep42_node_id(ip)
        if not nid:
            return
        with self._lock:
            self.node_id = nid
            self._id_ip = ip
            self._id_minted_at = time.monotonic()
            for key in self._registered:
                self._due[key] = 0.0
        self._wake.set()
        logger.info("DHT node id re-minted for %s (BEP 42)", ip)

    def _self_endpoints(self) -> Set[Tuple[str, int]]:
        """Our own advertised endpoints, or an empty set if we cannot tell.

        Called from the DHT thread, so a failure here must not abort the sweep.
        """
        if not self._own_endpoints:
            return set()
        try:
            return {
                (str(host), int(port))
                for host, port in (self._own_endpoints() or [])
                if host and port
            }
        except Exception as exc:  # noqa: BLE001 - counting must never break discovery
            logger.debug("Could not resolve own endpoints: %s", exc)
            return set()

    def _record_finet_peers(self, peers) -> int:
        """Remember which Fi.Net nodes the DHT just showed us.

        Returns how many of them are *other* nodes.

        Caller holds the lock.  Every peer returned under a Fi.Net infohash is
        another Fi.Net node — nobody else announces those keys — so this is the
        honest count of "how many Fi.Net nodes the swarm can see", with our own
        address removed: a node announces the very keys it looks up, so the DHT
        hands our own endpoint back to us and counting it would report a swarm
        of one to a node that is perfectly alone.  Pruned on every write, which
        both answers "is anyone live right now" and keeps the dict from growing
        without bound on a long-running node.
        """
        now = time.monotonic()
        own = self._self_endpoints()
        own_ports = {int(port) for port in self._registered.values() if port}
        observed = set(self._observed_ips)
        others = 0
        for peer in peers:
            try:
                node = (str(peer[0]), int(peer[1]))
            except (TypeError, ValueError, IndexError):
                continue
            if node in own or (node[0] in observed and node[1] in own_ports):
                self._finet_peers.pop(node, None)
                continue
            self._finet_peers[node] = now
            others += 1
        cutoff = now - self.FINET_PEER_TTL
        for address in [a for a, seen in self._finet_peers.items() if seen < cutoff]:
            del self._finet_peers[address]
        return others

    def _finet_peers_recent(self) -> int:
        """How many distinct Fi.Net nodes we saw within :attr:`FINET_PEER_TTL`.

        Caller holds the lock.
        """
        cutoff = time.monotonic() - self.FINET_PEER_TTL
        return sum(1 for seen in self._finet_peers.values() if seen >= cutoff)

    def _presence_ping(self, sock: socket.socket) -> bool:
        """Send one ``find_node`` aimed at ourselves so the DHT keeps us.

        Returns False when there is nobody to talk to yet (no lookup has
        succeeded and no bootstrap router has resolved), which the caller
        treats as "retry shortly" rather than "we are announced".

        Fire-and-forget on purpose: a neighbour that has gone away must not
        stall the cadence for a full RPC timeout, and the answer is not needed
        — in BEP 5 it is the *query* that matters, because every query makes
        the receiver insert the sender into its own routing table.  Any reply
        that does arrive is counted by the lookup thread's next receive.
        """
        with self._lock:
            pool = list(self._good_nodes)
            if not pool:
                pool = list(self._seeds)
        if not pool:
            return False
        ip, port = secrets.choice(pool)
        tid = secrets.token_bytes(2)
        message = {
            b"t": tid,
            b"y": b"q",
            b"q": b"find_node",
            b"a": {b"id": self.node_id, b"target": self.node_id},
        }
        try:
            sock.sendto(bencode(message), (ip, port))
        except Exception:
            return False
        with self._lock:
            self._stats["packets_sent"] = int(self._stats["packets_sent"]) + 1
            self._stats["presence_pings"] = int(self._stats["presence_pings"]) + 1
            self._stats["last_packet"] = time.time()
        return True

    def _presence_loop(self, sock: socket.socket) -> None:
        """Keep Fi.Net visible in the swarm on a fast, independent cadence.

        A DHT node only learns about us when we send it something.  Waiting for
        the next multi-minute lookup sweep to do that means a node that starts
        Fi.Net and then sits idle is effectively invisible to everybody else —
        which is exactly the case that has to work if "everyone can talk to
        everyone" is going to be true.  Pinging inside the requested
        0.25-0.75 s window keeps our routing-table entry warm.

        The socket is shared with the lookup thread.  That is deliberate: the
        ping must leave from the same port we receive on, otherwise the remote
        node files us under an ephemeral port that nothing is listening to and
        its later queries to us go nowhere.  Sending never blocks on receiving,
        so the two threads cannot deadlock.
        """
        while self._running and not self._presence_stop.is_set():
            wait = self._next_presence - time.monotonic()
            if wait > 0:
                self._presence_stop.wait(timeout=wait)
                continue
            if not self._presence_ping(sock):
                self._next_presence = time.monotonic() + 0.5
                self._presence_stop.wait(timeout=0.5)
                continue
            interval = random.uniform(*self.presence_window)
            with self._lock:
                pool = len(self._good_nodes) or len(self._seeds)
            if pool < 2:
                interval *= 3.0
            self._next_presence = time.monotonic() + interval

    def _get_peers(
        self, sock: socket.socket, target: bytes, announce_port: Optional[int]
    ) -> Tuple[Set[Tuple[str, int]], int]:
        """Iterative get_peers; optionally announce_peer to nodes that gave a token.

        Returns the discovered peers and how many DHT nodes actually replied,
        which is what the UI reports as "connected to the network".
        """
        candidates: Dict[bytes, Tuple[str, int]] = {}
        responded = 0
        with self._lock:
            seeds = list(self._seeds)
        seed_reqs = [
            (ip, port, "find_node", {b"id": self.node_id, b"target": target})
            for ip, port in seeds
        ]

        def _on_seed(idx: int, resp: Dict) -> None:
            nonlocal responded
            ip, port = seeds[idx]
            responded += 1
            with self._lock:
                self._stats["responding_nodes"] = max(
                    int(self._stats["responding_nodes"]), int(responded)
                )
                if self._stats["state"] == "connecting":
                    self._stats["state"] = "searching"
            body = resp.get(b"r")
            if not isinstance(body, dict):
                return
            rid = body.get(b"id")
            if isinstance(rid, bytes) and len(rid) == 20:
                candidates.setdefault(rid, (ip, port))
            nodes_raw = body.get(b"nodes")
            if isinstance(nodes_raw, bytes):
                for node_id, node_ip, node_port in _decode_nodes(nodes_raw):
                    candidates.setdefault(node_id, (node_ip, node_port))

        self._rpc_batch(sock, seed_reqs, on_reply=_on_seed)

        queried: Set[bytes] = set()
        peers: Set[Tuple[str, int]] = set()
        tokens: Dict[bytes, bytes] = {}
        for _round in range(6):
            if not self._running:
                break
            unqueried = sorted(
                ((_xor_distance(nid, target), nid) for nid in candidates if nid not in queried),
                key=lambda pair: pair[0],
            )
            batch = [nid for _dist, nid in unqueried[:4]]
            if not batch:
                break
            batch_reqs = []
            for node_id in batch:
                queried.add(node_id)
                ip, port = candidates[node_id]
                batch_reqs.append((ip, port, "get_peers", {b"id": self.node_id, b"info_hash": target}))
            batch_resps = self._rpc_batch(sock, batch_reqs)
            for idx, resp in batch_resps.items():
                node_id = batch[idx]
                ip, port = candidates[node_id]
                responded += 1
                body = resp.get(b"r")
                if not isinstance(body, dict):
                    continue
                rid_raw = body.get(b"id")
                rid = rid_raw if isinstance(rid_raw, bytes) and len(rid_raw) == 20 else node_id
                candidates.setdefault(rid, (ip, port))
                values = body.get(b"values")
                if isinstance(values, list):
                    for value in values:
                        peer = _decode_peer(value)
                        if peer:
                            peers.add(peer)
                token = body.get(b"token")
                if isinstance(token, bytes) and token:
                    tokens[rid] = token
                nodes_raw = body.get(b"nodes")
                if isinstance(nodes_raw, bytes):
                    for node_id2, ip2, port2 in _decode_nodes(nodes_raw):
                        candidates.setdefault(node_id2, (ip2, port2))

        if announce_port and tokens:
            ranked = sorted(tokens.keys(), key=lambda nid: _xor_distance(nid, target))
            ann_reqs = []
            for node_id in ranked[:8]:
                ip, port = candidates.get(node_id, (None, None))
                if not ip:
                    continue
                ann_reqs.append((
                    ip,
                    port,
                    "announce_peer",
                    {
                        b"id": self.node_id,
                        b"info_hash": target,
                        b"implied_port": 0,
                        b"port": int(announce_port),
                        b"token": tokens[node_id],
                    },
                ))
            if ann_reqs:
                self._rpc_batch(sock, ann_reqs, timeout=1.5)
        return peers, responded

    def _loop(self) -> None:
        try:
            self._resolve_seeds()
            sock = self._ensure_socket()
        except Exception as exc:
            logger.info("Rendezvous socket unavailable: %s", exc)
            with self._lock:
                self._stats["state"] = "error"
                self._stats["last_error"] = str(exc)
            return
        try:
            for host, _port in (self._own_endpoints() or []):
                text = str(host or "")
                try:
                    if not ipaddress.ip_address(text).is_global:
                        continue
                except ValueError:
                    continue
                if bep42_node_id(text):
                    self._maybe_adopt_ip(text)
                    break
        except Exception:  # noqa: BLE001 - a failed probe keeps the random id
            logger.debug("BEP 42 id pre-mint failed", exc_info=True)
        with self._lock:
            self._stats["state"] = "connecting" if self._seeds else "no-routers"
            if not self._seeds:
                self._stats["last_error"] = "no DHT routers resolved"
        if not self._seeds:
            logger.info("Rendezvous has no reachable bootstrap routers")

        self._presence_stop.clear()
        self._next_presence = time.monotonic()
        self._presence_thread = threading.Thread(
            target=self._presence_loop, args=(sock,), name="finet-presence", daemon=True
        )
        self._presence_thread.start()
        last_seed_attempt = time.monotonic()
        try:
            while self._running:
                now = time.monotonic()
                with self._lock:
                    has_seeds = bool(self._seeds)
                if not has_seeds and now - last_seed_attempt >= 15.0:
                    last_seed_attempt = now
                    try:
                        self._resolve_seeds()
                    except Exception:
                        logger.debug("DHT seed re-resolve failed", exc_info=True)
                    with self._lock:
                        has_seeds = bool(self._seeds)
                        if has_seeds and self._stats["state"] == "no-routers":
                            self._stats["state"] = "connecting"
                            self._stats["last_error"] = ""
                with self._lock:
                    registered = dict(self._registered)
                    due = [key for key in registered if self._due.get(key, 0.0) <= now]
                for infohash in due:
                    if not self._running:
                        break
                    port = registered.get(infohash)
                    if port is None:
                        continue
                    try:
                        peers, responded = self._get_peers(sock, infohash, port)
                    except Exception as exc:
                        logger.debug("Rendezvous lookup failed: %s", exc)
                        with self._lock:
                            self._stats["last_error"] = str(exc)
                        continue
                    with self._lock:
                        self._stats["lookups"] = int(self._stats["lookups"]) + 1
                        self._stats["responding_nodes"] = int(responded)
                        self._stats["last_lookup"] = time.time()
                        others = self._record_finet_peers(peers)
                        self._stats["last_peers"] = others
                        self._stats["peers_found"] = int(self._stats["peers_found"]) + others
                        self._stats["state"] = "connected" if responded else "searching"
                        if not responded:
                            self._stats["last_error"] = "no DHT node answered"
                        else:
                            self._stats["last_error"] = ""
                        seen_before = self._due.get(infohash, 0.0) > 0.0
                        self._due[infohash] = now + (self.interval if seen_before or responded else 15.0)
                    if peers:
                        try:
                            self.on_peers(sorted(peers), infohash)
                        except Exception as exc:
                            logger.debug("Rendezvous on_peers failed: %s", exc)
                with self._lock:
                    upcoming = [t for t in self._due.values() if t > time.monotonic()]
                wait = min(upcoming) - time.monotonic() if upcoming else 5.0
                self._wake.wait(timeout=max(0.5, min(wait, 10.0)))
                self._wake.clear()
        finally:
            self._presence_stop.set()
            thread, self._presence_thread = self._presence_thread, None
            if thread and thread.is_alive():
                thread.join(timeout=1.0)
            try:
                sock.close()
            except Exception:
                pass
