"""Automatic relay ("super node") support.

A large share of the internet sits behind carrier-grade NAT — mobile 4G being
the obvious case.  Such a node can only ever *dial out*: it has no way to accept
an inbound connection, so two of them can never reach each other directly no
matter how good the rendezvous is.

Fi.Net handles that the way it should need no configuration: a node that *can*
accept inbound connections — because UPnP/NAT-PMP opened a port, or because it
holds a public address — automatically offers itself as a free relay for the
nodes that cannot.  The role is derived from the network conditions, not chosen
by the user, although :mod:`finet.core.account` lets them opt out.

The relay is a **store-and-forward relay at the Fi.Net packet layer**, not a
byte-level TCP proxy.  That matters:

* it reuses the existing packet framing and ``_dispatch`` path, so a relayed
  user is a first-class peer — server rooms, broadcasts and voice all keep
  working with no special cases;
* the relay never has to understand the payload, so it cannot break a protocol
  it has not been taught;
* a reply does not need a second lookup: the relay learns the return route from
  the first packet it forwards, and hands it straight back to the connection the
  request arrived on.

Wire format, all under ``action="relay"`` / ``protocol="finet/relay"``:

``register``   client -> relay   "count me in, I am behind hard NAT"
``registered`` relay  -> client  "ok, here is my nid and current load"
``refused``    relay  -> client  "I am full" (the client then picks another)
``forward``    any    -> relay   "deliver ``packet`` to ``to`` for me"
``deliver``    relay  -> client  the unwrapped packet, from ``from``
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("finet.relay")

PROTOCOL_RELAY = "finet/relay"

RELAY_KEY_PREFIX = "/finet/relay/"
RELAY_PATH_KEY_PREFIX = "/finet/relay-path/"

MAX_RELAY_CLIENTS = 64

MAX_RELAY_HOPS = 2

RELAY_TTL = 600.0

ROLE_DIRECT = "direct"
ROLE_RELAYED = "relayed"
ROLE_UNKNOWN = "unknown"


def _conn_nid(conn: Any) -> str:
    """The nID a connection proved in its (signed) hello, or ``""``."""
    return str((getattr(conn, "profile", None) or {}).get("nid") or "")


def relay_key(nid: str) -> str:
    return f"{RELAY_KEY_PREFIX}{nid}"


def relay_path_key(nid: str) -> str:
    return f"{RELAY_PATH_KEY_PREFIX}{nid}"


def _is_global_routable_ip(host: str) -> bool:
    """True when ``host`` is a global routable IP (excluding RFC1918, loopback, CGNAT 100.64/10)."""
    text = str(host or "").strip()
    if not text:
        return False
    try:
        addr = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return False
    if not addr.is_global or addr.is_private or addr.is_loopback or addr.is_link_local:
        return False
    if isinstance(addr, ipaddress.IPv4Address) and addr in ipaddress.ip_network("100.64.0.0/10"):
        return False
    return True


def classify_role(
    *,
    nat_state: str = "",
    public_ip: str = "",
    local_ip: str = "",
    inbound_confirmed: bool = False,
    nat_external_ip: str = "",
) -> str:
    """Decide whether this node can accept inbound connections.

    ``inbound_confirmed`` is the only *proof* — it means a real peer managed to
    open a connection to us.  Everything else is inference, so it is trusted in
    descending order of strength: a router that accepted a port mapping on a
    real public IP matching STUN, then a public address that is also our local
    address (no NAT at all).

    A node behind carrier-grade NAT (``100.64.0.0/10``), private double-NAT, or
    a router whose external IP differs from STUN cannot accept inbound
    connections even when UPnP says ``mapped``, so it is classified as
    ``ROLE_RELAYED``.
    """
    if inbound_confirmed:
        return ROLE_DIRECT
    if nat_state == "mapped":
        ext = str(nat_external_ip or "").strip()
        pub = str(public_ip or "").strip()
        if ext and not _is_global_routable_ip(ext):
            return ROLE_RELAYED
        if ext and pub and ext != pub:
            return ROLE_RELAYED
        return ROLE_DIRECT
    if public_ip and local_ip and public_ip == local_ip and _is_global_routable_ip(public_ip):
        return ROLE_DIRECT
    if nat_state in ("unavailable", "disabled"):
        return ROLE_RELAYED
    return ROLE_UNKNOWN


class _RelayWriter:
    """Stand-in for a ``StreamWriter`` on a peer we reach through a relay.

    The server-room code reads ``conn.writer.get_extra_info("peername")`` for
    the member's address.  A relayed member has no such socket, so it gets a
    placeholder rather than a ``None`` that would raise inside a room join.
    """

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        if name in ("peername", "sockname"):
            return ("relay", 0)
        return default

    def close(self) -> None:  # pragma: no cover - nothing to close
        pass

    def is_closing(self) -> bool:
        return False


class RelayPeer:
    """A peer we can only reach through a relay.

    Mirrors the parts of :class:`finet.network.node.PeerConnection` that the
    dispatcher, the server rooms and ``broadcast`` touch, so a relayed user needs
    no special case anywhere else.
    """

    def __init__(
        self,
        nid: str,
        peer_id: str,
        relay_nid: str,
        send_via: Callable[[str, Dict[str, Any]], Any],
        profile: Optional[Dict[str, Any]] = None,
    ):
        self.nid = nid
        self.peer_id = peer_id or f"relay:{nid[:16]}"
        self.profile = dict(profile or {})
        self.profile.setdefault("nid", nid)
        self.relay_nid = relay_nid
        self.alive = True
        self.from_roster = False
        # Set once a signed room join proved the nID↔signing-key binding.  A
        # relay-supplied ``from_profile`` must not be able to rewrite that
        # identity afterwards.
        self.identity_verified = False
        self.outbound = False
        self.encrypted = False
        # A relayed link has no transport keys of its own.  Room traffic that
        # uses it is sealed with the room key instead; ``relayed`` lets the
        # server-packet gate tell that case apart from a plaintext direct link,
        # which must stay refused.
        self.relayed = True
        self.listen_port = 0
        self.reader = None
        self.writer = _RelayWriter()
        self._send_via = send_via
        self._send_lock = asyncio.Lock()

    async def send(self, packet: Dict[str, Any]) -> bool:
        if not self.alive:
            return False
        try:
            async with self._send_lock:
                return bool(await self._send_via(self.nid, packet))
        except Exception:
            logger.debug("relayed send to %s failed", self.nid[:12], exc_info=True)
            return False

    def close(self) -> None:
        self.alive = False


class RelayService:
    """The relay half: run by a node that can accept inbound connections.

    Two maps, and the difference between them matters:

    ``clients``  nodes that explicitly registered with us.  They are behind hard
                 NAT, so this connection is the *only* way to reach them.
    ``routes``   the last connection a packet arrived on for a given nid.  This
                 is what makes replies cheap: the answer to a forwarded packet
                 goes straight back down the connection the question came in on,
                 without a second DHT lookup and without needing the original
                 sender to be dialable.
    """

    OFFLINE_TTL = 72.0 * 3600.0
    OFFLINE_MAX_PER_RECIPIENT = 50
    OFFLINE_MAX_PACKET_BYTES = 32 * 1024

    def __init__(self, node: Any):
        self._node = node
        self.clients: Dict[str, Any] = {}
        self.routes: Dict[str, Any] = {}
        self.max_clients = MAX_RELAY_CLIENTS
        self.forwarded = 0
        self.delivered = 0
        self.refused = 0
        self.failed = 0
        self._mailbox: Dict[str, List[Dict[str, Any]]] = {}

    # ── accounting ───────────────────────────────────────────────────────────
    @property
    def load(self) -> int:
        return len(self.clients)

    @property
    def capacity(self) -> int:
        return self.max_clients

    def has_room(self) -> bool:
        return len(self.clients) < self.max_clients

    def status(self) -> Dict[str, Any]:
        return {
            "clients": len(self.clients),
            "routes": len(self.routes),
            "capacity": self.capacity,
            "forwarded": self.forwarded,
            "delivered": self.delivered,
            "refused": self.refused,
            "failed": self.failed,
            "mailbox_recipients": len(self._mailbox),
        }

    @classmethod
    def _is_offline_storable(cls, packet: Any) -> bool:
        if not isinstance(packet, dict):
            return False
        if packet.get("protocol") != "/finet/t2t/1.0.0" or packet.get("action") != "msg":
            return False
        payload = packet.get("payload")
        if not isinstance(payload, dict) or not isinstance(payload.get("e2ee"), dict):
            return False
        try:
            raw = json.dumps(packet, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            return False
        return len(raw) <= cls.OFFLINE_MAX_PACKET_BYTES

    def _prune_mailbox(self, to_nid: str, now: Optional[float] = None) -> List[Dict[str, Any]]:
        ts = time.time() if now is None else now
        bucket = self._mailbox.get(to_nid)
        if not bucket:
            self._mailbox.pop(to_nid, None)
            return []
        fresh = [item for item in bucket if ts - float(item.get("stored_at", 0.0)) <= self.OFFLINE_TTL]
        if fresh:
            self._mailbox[to_nid] = fresh
        else:
            self._mailbox.pop(to_nid, None)
        return fresh

    def store_offline(self, to_nid: str, packet: Dict[str, Any]) -> bool:
        """Hold one sealed E2EE T2T message for an offline peer (max 50/peer, 72h TTL)."""
        nid = str(to_nid or "").strip()
        if not nid or not self._is_offline_storable(packet):
            return False
        now = time.time()
        bucket = self._prune_mailbox(nid, now=now)
        src_payload = dict(packet.get("payload") or {})
        src_payload["offline_stored"] = True
        pkt_copy = dict(packet)
        pkt_copy["payload"] = src_payload
        sender_nid = str((src_payload.get("sender") or {}).get("nid") or "")
        msg_id = str(src_payload.get("id") or "")
        if not msg_id:
            msg_id = hashlib.sha256(
                json.dumps(src_payload.get("e2ee") or {}, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:24]
        dedup = f"{sender_nid}:{msg_id}"
        if any(item.get("dedup") == dedup for item in bucket):
            return True
        while len(bucket) >= self.OFFLINE_MAX_PER_RECIPIENT:
            bucket.pop(0)
        bucket.append({"stored_at": now, "dedup": dedup, "packet": pkt_copy})
        self._mailbox[nid] = bucket
        return True

    async def flush_offline(self, to_nid: str, conn: Any) -> int:
        """Deliver any cached offline packets for ``to_nid`` over ``conn``."""
        nid = str(to_nid or "").strip()
        if not nid or conn is None or not getattr(conn, "alive", False):
            return 0
        bucket = self._prune_mailbox(nid)
        if not bucket:
            return 0
        self._mailbox.pop(nid, None)
        delivered = 0
        remaining: List[Dict[str, Any]] = []
        relay_nid = str(getattr(getattr(self._node, "account", None), "nid", "") or "")
        for idx, item in enumerate(bucket):
            pkt = item.get("packet")
            if not isinstance(pkt, dict):
                continue
            payload = pkt.get("payload") or {}
            sender = payload.get("sender") or {}
            envelope = {
                "action": "relay",
                "protocol": PROTOCOL_RELAY,
                "payload": {
                    "sub": "deliver",
                    "from": str(sender.get("nid") or ""),
                    "from_peer": "",
                    "from_profile": dict(sender) if isinstance(sender, dict) else {},
                    "relay_nid": relay_nid,
                    "hops": 0,
                    "packet": pkt,
                },
            }
            if getattr(conn, "alive", False) and await conn.send(envelope):
                delivered += 1
            else:
                remaining = bucket[idx:]
                break
        if remaining:
            self._mailbox[nid] = remaining + self._mailbox.get(nid, [])
        if delivered:
            logger.info("Delivered %d offline T2T message(s) to %s", delivered, nid[:12])
        return delivered

    def forget(self, conn: Any) -> None:
        """Drop every mapping that pointed at a connection that has gone away."""
        touched = False
        for store in (self.clients, self.routes):
            for nid in [n for n, c in store.items() if c is conn]:
                store.pop(nid, None)
                touched = True
        if touched and getattr(self._node, "dedicated", False):
            try:
                task = asyncio.get_running_loop().create_task(self._send_roster())
                tasks = getattr(self._node, "_bg_tasks", None)
                if tasks is not None:
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
            except RuntimeError:
                pass

    # ── control traffic ──────────────────────────────────────────────────────
    async def handle(self, conn: Any, payload: Dict[str, Any]) -> bool:
        """Handle one ``finet/relay`` payload.  Returns True when consumed."""
        sub = payload.get("sub")
        if sub == "register":
            await self._register(conn, payload)
            return True
        if sub == "forward":
            await self._forward(conn, payload)
            return True
        if sub == "unregister":
            nid = str(payload.get("nid") or "")
            if nid and self.clients.get(nid) is conn:
                self.clients.pop(nid, None)
                await self._send_roster()
            return True
        if sub == "store_offline":
            to_nid = str(payload.get("to") or "").strip()
            pkt = payload.get("packet")
            if to_nid and isinstance(pkt, dict):
                self.store_offline(to_nid, pkt)
            return True
        if sub == "fetch_offline":
            proven = _conn_nid(conn)
            if proven:
                await self.flush_offline(proven, conn)
            return True
        return False

    # ── roster ───────────────────────────────────────────────────────────────
    def _roster_entries(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for nid, conn in list(self.clients.items()):
            profile = dict(getattr(conn, "profile", None) or {})
            if not profile.get("nid"):
                profile["nid"] = nid
            out.append(
                {
                    "nid": nid,
                    "peer_id": str(getattr(conn, "peer_id", "") or ""),
                    "profile": profile,
                }
            )
        return out

    async def _send_roster(self) -> None:
        """Tell every client who else is on this server.

        Only a server the user runs themselves does this: it is their group,
        and the names are the whole point ("who is on my VPS").  An incidental
        relay carries unrelated nodes and must not leak them to one another.
        """
        if not getattr(self._node, "dedicated", False):
            return
        entries = self._roster_entries()
        if not entries:
            return
        for nid, conn in list(self.clients.items()):
            if not getattr(conn, "alive", False):
                continue
            payload = {
                "sub": "roster",
                "relay_nid": self._node.account.nid,
                "clients": [e for e in entries if e["nid"] != nid],
            }
            try:
                await conn.send(
                    {"action": "relay", "protocol": PROTOCOL_RELAY, "payload": payload}
                )
            except Exception:
                logger.debug("roster to %s failed", nid[:12], exc_info=True)

    async def _register(self, conn: Any, payload: Dict[str, Any]) -> None:
        nid = str(payload.get("nid") or "")
        if not nid or nid == self._node.account.nid:
            return
        proven = _conn_nid(conn)
        if proven and nid != proven:
            logger.warning("Refused a relay registration for a foreign nID")
            return
        if not getattr(self._node, "relay_enabled", True):
            self.refused += 1
            await conn.send(
                {
                    "action": "relay",
                    "protocol": PROTOCOL_RELAY,
                    "payload": {"sub": "refused", "reason": "disabled", "relay_nid": self._node.account.nid},
                }
            )
            return
        if nid not in self.clients and not self.has_room():
            self.refused += 1
            await conn.send(
                {
                    "action": "relay",
                    "protocol": PROTOCOL_RELAY,
                    "payload": {"sub": "refused", "reason": "full", "relay_nid": self._node.account.nid},
                }
            )
            return
        self.clients[nid] = conn
        self.routes[nid] = conn
        await conn.send(
            {
                "action": "relay",
                "protocol": PROTOCOL_RELAY,
                "payload": {
                    "sub": "registered",
                    "relay_nid": self._node.account.nid,
                    "relay_peer": self._node.peer_id,
                    "capacity": self.capacity,
                    "load": self.load,
                },
            }
        )
        logger.info("Relaying for %s (%d clients)", nid[:12], len(self.clients))
        await self._send_roster()
        await self.flush_offline(nid, conn)

    async def _forward(self, conn: Any, payload: Dict[str, Any]) -> None:
        to_nid = str(payload.get("to") or "")
        from_nid = str(payload.get("from") or "")
        inner = payload.get("packet")
        hops = payload.get("hops") or 0
        if not to_nid or not isinstance(inner, dict):
            return
        try:
            hops = int(hops)
        except (TypeError, ValueError):
            return
        proven = _conn_nid(conn)
        if from_nid and proven and from_nid != proven:
            logger.warning("Dropped a relayed packet with a forged sender nID")
            return
        from_peer = str(payload.get("from_peer") or "")
        # ``from`` is the hop that actually sent the packet; ``source`` is the
        # node that started the route.  Keeping them apart lets a two-hop
        # forward authenticate each link while the receiver still sees the
        # original sender.
        source_nid = str(payload.get("source") or from_nid)
        # The first relay can verify the peer id against the link it arrived
        # on.  Later hops carry the original id so a two-hop route does not
        # rename the sender to the intermediate relay.
        if (
            hops <= 1
            and from_peer
            and getattr(conn, "peer_id", "")
            and from_peer != getattr(conn, "peer_id", "")
        ):
            logger.warning("Dropped a relayed packet with a forged sender peer id")
            return
        from_profile = payload.get("from_profile")
        if not isinstance(from_profile, dict):
            from_profile = None
        if hops > MAX_RELAY_HOPS:
            self.failed += 1
            logger.debug("Dropping relayed packet after %d hops", hops)
            return
        for routed_nid in (source_nid, from_nid):
            if routed_nid and routed_nid != self._node.account.nid:
                self.routes[routed_nid] = conn
        self.forwarded += 1
        if await self.deliver(
            to_nid,
            source_nid,
            inner,
            conn,
            hops,
            from_peer=from_peer,
            from_profile=from_profile,
        ):
            self.delivered += 1
        else:
            if self._is_offline_storable(inner):
                self.store_offline(to_nid, inner)
            self.failed += 1

    async def deliver(
        self,
        to_nid: str,
        from_nid: str,
        inner: Dict[str, Any],
        via_conn: Any = None,
        hops: int = 0,
        from_peer: str = "",
        from_profile: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Hand ``inner`` to ``to_nid``, directly or through another relay."""
        source_peer = str(from_peer or (getattr(via_conn, "peer_id", "") if via_conn else ""))
        if isinstance(from_profile, dict):
            source_profile = dict(from_profile)
        else:
            source_profile = dict(getattr(via_conn, "profile", None) or {}) if via_conn else {}
        envelope = {
            "action": "relay",
            "protocol": PROTOCOL_RELAY,
            "payload": {
                "sub": "deliver",
                "from": from_nid,
                "from_peer": source_peer,
                "from_profile": source_profile,
                "relay_nid": self._node.account.nid,
                "hops": hops,
                "packet": inner,
            },
        }
        target = self.clients.get(to_nid) or self.routes.get(to_nid)
        if target is not None:
            if getattr(target, "alive", False) and await target.send(envelope):
                return True
            if self.clients.get(to_nid) is target:
                self.clients.pop(to_nid, None)
            if self.routes.get(to_nid) is target:
                self.routes.pop(to_nid, None)
        if await self._node.deliver_direct(to_nid, envelope):
            return True
        if hops < MAX_RELAY_HOPS:
            return await self._node.send_via_relay(
                to_nid,
                inner,
                hops + 1,
                exclude=via_conn,
                from_nid=from_nid,
                from_peer=source_peer,
                from_profile=source_profile,
            )
        return False


def relay_candidates(dht: Any, *, exclude_nid: str = "", now: Optional[float] = None) -> list:
    """Relays this node could use, freshest and least loaded first."""
    now = time.time() if now is None else now
    out = []
    for key, value in dht.scan_prefix(RELAY_KEY_PREFIX):
        nid = key[len(RELAY_KEY_PREFIX):]
        if not nid or nid == exclude_nid:
            continue
        try:
            ts = float(value.get("ts") or 0.0)
        except (TypeError, ValueError):
            continue
        if now - ts > RELAY_TTL:
            continue
        out.append(
            {
                "nid": nid,
                "peer_id": value.get("peer_id", ""),
                "addrs": list(value.get("addrs") or []),
                "capacity": int(value.get("capacity") or 0),
                "load": int(value.get("load") or 0),
                "ts": ts,
            }
        )
    out.sort(key=lambda r: (r["load"], -r["ts"]))
    return out


def relay_path_for(dht: Any, nid: str, *, now: Optional[float] = None) -> str:
    """Which relay is ``nid`` reachable through?  Empty when we do not know."""
    now = time.time() if now is None else now
    value = dht.get(relay_path_key(nid))
    if not isinstance(value, dict):
        return ""
    try:
        ts = float(value.get("ts") or 0.0)
    except (TypeError, ValueError):
        return ""
    if now - ts > RELAY_TTL:
        return ""
    return str(value.get("relay") or "")
