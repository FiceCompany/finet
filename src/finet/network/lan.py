"""LAN discovery for Fi.linklocal — UDP broadcast + optional mDNS."""
from __future__ import annotations

import json
import logging
import socket
import threading
import time
import uuid
from typing import Callable, Dict, Optional, Tuple

from finet.core.config import DEFAULT_TCP_PORT, DEFAULT_UDP_DISCOVERY_PORT, MDNS_SERVICE_TYPE

logger = logging.getLogger("finet.lan")


_IP_CACHE: Optional[Tuple[str, Tuple[str, ...]]] = None
_IP_CACHE_TS = 0.0
_IP_CACHE_TTL = 30.0


def _refresh_ip_cache() -> Tuple[str, Tuple[str, ...]]:
    primary = ""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.4)
            s.connect(("8.8.8.8", 80))
            primary = s.getsockname()[0]
    except Exception:
        primary = ""
    ips = set()
    if primary:
        ips.add(primary)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if addr and not addr.startswith("127."):
                ips.add(addr)
    except Exception:
        pass
    if not ips:
        ips.add("127.0.0.1")
    return primary or sorted(ips)[0], tuple(sorted(ips))


def _ip_info() -> Tuple[str, Tuple[str, ...]]:
    """Cached (primary_ip, all_local_ips); refreshes every ``_IP_CACHE_TTL``."""
    global _IP_CACHE, _IP_CACHE_TS
    now = time.monotonic()
    if _IP_CACHE is None or now - _IP_CACHE_TS > _IP_CACHE_TTL:
        try:
            _IP_CACHE = _refresh_ip_cache()
        except Exception:
            _IP_CACHE = ("127.0.0.1", ("127.0.0.1",))
        _IP_CACHE_TS = now
    return _IP_CACHE


def _local_ip() -> str:
    return _ip_info()[0]


def _broadcast_targets() -> Tuple[str, ...]:
    """Every address worth shouting at.

    ``<broadcast>`` alone only leaves through the default route, so a machine
    whose default gateway is a VPN never reaches its real LAN.  Adding the
    directed broadcast of each interface fixes that.
    """
    out = ["<broadcast>", "255.255.255.255"]
    for ip in _ip_info()[1]:
        if ip.startswith("127.") or "." not in ip:
            continue
        head = ip.rsplit(".", 1)[0]
        out.append(f"{head}.255")
    seen = set()
    uniq = []
    for target in out:
        if target not in seen:
            seen.add(target)
            uniq.append(target)
    return tuple(uniq)


class LANDiscovery:
    """
    Advertise and browse Fi.Net peers on the local network.
    Primary: UDP broadcast on DEFAULT_UDP_DISCOVERY_PORT (reliable on Windows).
    Optional: mDNS via zeroconf when available.
    """

    #: Seconds a discovered peer stays listed after its last announce.
    #: Announces repeat every ~3 s, so this only hides peers that left the LAN.
    PEER_TTL = 25.0

    def __init__(
        self,
        linklocal: str,
        nid: str,
        display_name: str,
        port: int = DEFAULT_TCP_PORT,
        on_peer: Optional[Callable[[Dict], None]] = None,
        udp_port: int = DEFAULT_UDP_DISCOVERY_PORT,
        device_name: str = "",
        device_platform: str = "",
        device_id: str = "",
    ):
        self.linklocal = linklocal
        self.nid = nid
        self.display_name = display_name
        self.port = port
        self.udp_port = udp_port
        self.device_name = str(device_name or "")[:64]
        self.device_platform = str(device_platform or "")[:32]
        self.device_id = str(device_id or "")[:64]
        self.on_peer = on_peer
        self.peers: Dict[str, Dict] = {}
        self._peer_seen: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._instance = uuid.uuid4().hex[:12]
        self._bound_udp_port = udp_port
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._sock: Optional[socket.socket] = None
        self._zc = None
        self._info = None
        self._browser = None

    def start(self) -> None:
        self._running = True
        self._start_udp()
        # mDNS optional — disabled by default (zeroconf often hangs on Windows)
        # Enable with FINET_MDNS=1
        import os
        if os.environ.get("FINET_MDNS", "").strip() in ("1", "true", "yes"):
            self._start_mdns()

    def stop(self) -> None:
        self._running = False
        sock = self._sock
        self._sock = None
        try:
            if sock:
                sock.close()
        except Exception:
            pass
        try:
            if self._zc and self._info:
                self._zc.unregister_service(self._info)
        except Exception:
            pass
        try:
            if self._zc:
                self._zc.close()
        except Exception:
            pass
        self._zc = None
        self._info = None
        self._browser = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def _announce_payload(self) -> bytes:
        return json.dumps(
            {
                "type": "FINET_ANNOUNCE",
                "linklocal": self.linklocal,
                "nid": self.nid,
                "name": self.display_name,
                "port": self.port,
                "host": _local_ip(),
                "udp_port": self._bound_udp_port,
                "instance": self._instance,
                "device_name": self.device_name,
                "device_platform": self.device_platform,
                "device_id": self.device_id,
            }
        ).encode("utf-8")

    def _discover_payload(self) -> bytes:
        return json.dumps({"type": "FINET_DISCOVER", "instance": self._instance}).encode("utf-8")

    def _start_udp(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            sock.bind(("", self.udp_port))
        except OSError as e:
            logger.warning("UDP discovery bind failed: %s", e)
            # Another Fi.Net process holds 9401.  Announcing from an ephemeral
            # port still works because peers answer to the source address they
            # saw, not to the well-known port.
            try:
                sock.bind(("", 0))
            except OSError:
                try:
                    sock.close()
                except OSError:
                    pass
                return
        sock.settimeout(1.0)
        self._sock = sock
        try:
            self._bound_udp_port = int(sock.getsockname()[1]) or self.udp_port
        except Exception:
            self._bound_udp_port = self.udp_port

        def loop():
            while self._running:
                self._broadcast(self._discover_payload())
                self._broadcast(self._announce_payload())
                self._prune()
                deadline = time.time() + 3
                while self._running and time.time() < deadline:
                    sock = self._sock
                    if sock is None:
                        break
                    try:
                        data, addr = sock.recvfrom(65535)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    except Exception:
                        continue
                    try:
                        self._handle_udp(data, addr)
                    except Exception:
                        # One malformed announce must not kill the discovery
                        # thread for the whole session.
                        logger.debug("UDP announce handling failed", exc_info=True)

        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def _broadcast(self, payload: bytes) -> None:
        sock = self._sock
        if sock is None:
            return
        for target in _broadcast_targets():
            try:
                sock.sendto(payload, (target, self.udp_port))
            except Exception:
                logger.debug("LAN broadcast to %s failed", target, exc_info=True)

    #: An announce is a few hundred bytes; anything bigger is not one.
    MAX_DATAGRAM = 4096
    #: Live LAN peers kept at once.  Anybody on the segment can broadcast
    #: announces with invented identities, so the table is bounded.
    MAX_LAN_PEERS = 512

    def _handle_udp(self, data: bytes, addr) -> None:
        if len(data) > self.MAX_DATAGRAM:
            return
        try:
            pkt = json.loads(data.decode("utf-8"))
        except Exception:
            return
        if not isinstance(pkt, dict):
            return
        typ = pkt.get("type")
        if typ == "FINET_DISCOVER":
            if pkt.get("instance") == self._instance:
                return
            try:
                sock = self._sock
                if sock:
                    # Answer where we were actually reached: a second Fi.Net
                    # process may own 9401 and never see a reply sent there.
                    sock.sendto(self._announce_payload(), (addr[0], int(addr[1] or self.udp_port)))
            except Exception:
                logger.debug("LAN discover reply failed", exc_info=True)
            return
        if typ != "FINET_ANNOUNCE":
            return
        linklocal = pkt.get("linklocal", "")
        if not linklocal or not isinstance(linklocal, str) or len(linklocal) > 64:
            return
        if pkt.get("instance") == self._instance:
            return
        nid_value = pkt.get("nid", "")
        name_value = pkt.get("name", linklocal)
        if not isinstance(nid_value, str) or len(nid_value) > 128:
            return
        if not isinstance(name_value, str):
            name_value = linklocal
        name_value = name_value[:64]
        # The UDP source is where the announce actually came from; the ``host``
        # field is self-reported and is 127.0.0.1 on a machine with no routable
        # address, which made every receiver dial its own loopback instead.
        host = (addr[0] if addr else "") or pkt.get("host") or ""
        try:
            port = int(pkt.get("port") or self.port)
        except Exception:
            port = self.port
        if not 0 < port < 65536:
            port = self.port
        if linklocal == self.linklocal and host in self._own_ips() and port == self.port:
            # Same account, same machine, same listener: that is us.
            return
        key = f"{linklocal}|{host}:{port}"
        peer = {
            "linklocal": linklocal,
            "nid": nid_value,
            "name": name_value,
            "host": host,
            "port": port,
            "mode": "locals",
            "peer_key": key,
            "device_name": str(pkt.get("device_name") or "")[:64],
            "device_platform": str(pkt.get("device_platform") or "")[:32],
            "device_id": str(pkt.get("device_id") or "")[:64],
        }
        with self._lock:
            previous = self.peers.get(key)
            if previous is None and len(self.peers) >= self.MAX_LAN_PEERS:
                return
            self.peers[key] = peer
            self._peer_seen[key] = time.monotonic()
        if previous is None and self.on_peer:
            try:
                self.on_peer(peer)
            except Exception as e:
                logger.debug("on_peer error: %s", e)

    def _own_ips(self) -> Tuple[str, ...]:
        ips = set(_ip_info()[1])
        ips.add("127.0.0.1")
        return tuple(ips)

    def _prune(self) -> None:
        cutoff = time.monotonic() - self.PEER_TTL
        with self._lock:
            stale = [k for k, ts in self._peer_seen.items() if ts < cutoff]
            for key in stale:
                self.peers.pop(key, None)
                self._peer_seen.pop(key, None)

    def list_peers(self) -> list:
        """Currently live LAN peers, oldest announcement first."""
        self._prune()
        with self._lock:
            items = sorted(self.peers.items(), key=lambda kv: self._peer_seen.get(kv[0], 0.0))
        return [dict(peer) for _, peer in items]

    def _start_mdns(self) -> None:
        try:
            from zeroconf import ServiceBrowser, ServiceInfo, ServiceStateChange, Zeroconf
        except Exception as e:
            logger.info("zeroconf unavailable: %s", e)
            return
        try:
            ip = _local_ip()
            zc = Zeroconf()
            props = {
                b"linklocal": self.linklocal.encode(),
                b"nid": self.nid.encode(),
                b"name": self.display_name.encode("utf-8"),
                b"port": str(self.port).encode(),
            }
            service_name = f"finet-{self.linklocal}.{MDNS_SERVICE_TYPE}"
            info = ServiceInfo(
                MDNS_SERVICE_TYPE,
                service_name,
                addresses=[socket.inet_aton(ip)],
                port=self.port,
                properties=props,
                server=f"finet-{self.linklocal}.local.",
            )
            zc.register_service(info)

            def on_change(zeroconf, service_type, name, state_change):
                if state_change not in (ServiceStateChange.Added, ServiceStateChange.Updated):
                    return
                si = zeroconf.get_service_info(service_type, name)
                if not si:
                    return
                props2 = {
                    (k.decode() if isinstance(k, bytes) else k): (
                        v.decode() if isinstance(v, bytes) else v
                    )
                    for k, v in (si.properties or {}).items()
                }
                linklocal = props2.get("linklocal", "")
                if not linklocal:
                    return
                addrs = []
                for a in si.addresses:
                    try:
                        addrs.append(socket.inet_ntoa(a))
                    except Exception:
                        pass
                if not addrs:
                    return
                host = addrs[0]
                port = si.port or self.port
                if linklocal == self.linklocal and host in self._own_ips() and port == self.port:
                    return
                key = f"{linklocal}|{host}:{port}"
                peer = {
                    "linklocal": linklocal,
                    "nid": props2.get("nid", ""),
                    "name": props2.get("name", linklocal),
                    "host": host,
                    "port": port,
                    "mode": "locals",
                    "peer_key": key,
                }
                with self._lock:
                    previous = self.peers.get(key)
                    self.peers[key] = peer
                    self._peer_seen[key] = time.monotonic()
                if previous is None and self.on_peer:
                    self.on_peer(peer)

            self._browser = ServiceBrowser(zc, MDNS_SERVICE_TYPE, handlers=[on_change])
            self._zc = zc
            self._info = info
        except Exception as e:
            logger.info("mDNS unavailable (UDP discovery active): %s", e)
            self._zc = None

    def find_linklocal(self, linklocal: str) -> Optional[Dict]:
        self._prune()
        with self._lock:
            for peer in self.peers.values():
                if peer.get("linklocal") == linklocal:
                    return dict(peer)
        return None
