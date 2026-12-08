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
import logging
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("finet.relay")

#: Namespace for relay control traffic.
PROTOCOL_RELAY = "finet/relay"

#: ``/finet/relay/<nid>`` — "I can accept inbound connections, use me".
RELAY_KEY_PREFIX = "/finet/relay/"
#: ``/finet/relay-path/<nid>`` — "I am behind hard NAT, reach me via ``relay``".
RELAY_PATH_KEY_PREFIX = "/finet/relay-path/"

#: How many hard-NAT clients one node will relay for.  Each one costs a socket
#: and whatever traffic it forwards, so this stays deliberately modest.
MAX_RELAY_CLIENTS = 64

#: Maximum relay hops a forwarded packet may take.  Two is enough to cover
#: "client -> its relay -> the target's relay" and bounded so a stale record can
#: never turn into a forwarding loop.
MAX_RELAY_HOPS = 2

#: A relay advertisement older than this is ignored when picking a relay.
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


def classify_role(
    *,
    nat_state: str = "",
    public_ip: str = "",
    local_ip: str = "",
    inbound_confirmed: bool = False,
) -> str:
    """Decide whether this node can accept inbound connections.

    ``inbound_confirmed`` is the only *proof* — it means a real peer managed to
    open a connection to us.  Everything else is inference, so it is trusted in
    descending order of strength: a router that accepted a port mapping, then a
    public address that is also our local address (no NAT at all).

    A node that cannot establish any of those is assumed to be a hard-NAT client
    and is offered a relay instead.
    """
    if inbound_confirmed:
        return ROLE_DIRECT
    if nat_state == "mapped":
        return ROLE_DIRECT
    if public_ip and local_ip and public_ip == local_ip:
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
        #: True when the peer came from our server's roster rather than from a
        #: packet it forwarded; only those are removed when the roster shrinks.
        self.from_roster = False
        self.outbound = False
        #: A relayed peer has no socket of ours behind it, so it has no
        #: transport encryption to offer.  The attribute exists because the
        #: server-room handler reads ``conn.encrypted`` on every peer and used to
        #: raise AttributeError here, which silently killed every room that
        #: crossed a relay.  False is the honest answer: room content is refused
        #: on such a link instead of being accepted in the clear.
        self.encrypted = False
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

    def __init__(self, node: Any):
        self._node = node
        self.clients: Dict[str, Any] = {}
        self.routes: Dict[str, Any] = {}
        #: A user-run server raises this: carrying everybody is its whole job.
        self.max_clients = MAX_RELAY_CLIENTS
        self.forwarded = 0
        self.delivered = 0
        self.refused = 0
        self.failed = 0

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
        }

    def forget(self, conn: Any) -> None:
        """Drop every mapping that pointed at a connection that has gone away."""
        touched = False
        for store in (self.clients, self.routes):
            for nid in [n for n, c in store.items() if c is conn]:
                store.pop(nid, None)
                touched = True
        if touched and getattr(self._node, "dedicated", False):
            # The read loop is synchronous here; tell the remaining clients
            # that this member is gone without blocking the teardown.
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
        # Registering under somebody else's nID would take over their relayed
        # traffic (``clients`` wins over every other route).
        proven = _conn_nid(conn)
        if proven and nid != proven:
            logger.warning("Refused a relay registration for a foreign nID")
            return
        if not getattr(self._node, "relay_enabled", True):
            # The user switched relaying off, so we do not take on new clients.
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
            # A forged ``from`` would also poison ``routes`` below.
            logger.warning("Dropped a relayed packet with a forged sender nID")
            return
        if hops > MAX_RELAY_HOPS:
            self.failed += 1
            logger.debug("Dropping relayed packet after %d hops", hops)
            return
        if from_nid and from_nid != self._node.account.nid:
            # Remember how to answer: replies for `from_nid` come back this way.
            self.routes[from_nid] = conn
        self.forwarded += 1
        if await self.deliver(to_nid, from_nid, inner, conn, hops):
            self.delivered += 1
        else:
            self.failed += 1

    async def deliver(
        self,
        to_nid: str,
        from_nid: str,
        inner: Dict[str, Any],
        via_conn: Any = None,
        hops: int = 0,
    ) -> bool:
        """Hand ``inner`` to ``to_nid``, directly or through another relay."""
        envelope = {
            "action": "relay",
            "protocol": PROTOCOL_RELAY,
            "payload": {
                "sub": "deliver",
                "from": from_nid,
                "from_peer": getattr(via_conn, "peer_id", "") if via_conn else "",
                "from_profile": dict(getattr(via_conn, "profile", None) or {}) if via_conn else {},
                "relay_nid": self._node.account.nid,
                "hops": hops,
                "packet": inner,
            },
        }
        target = self.clients.get(to_nid) or self.routes.get(to_nid)
        if target is not None:
            if getattr(target, "alive", False) and await target.send(envelope):
                return True
            # The mapping is stale — the socket died without telling us.
            if self.clients.get(to_nid) is target:
                self.clients.pop(to_nid, None)
            if self.routes.get(to_nid) is target:
                self.routes.pop(to_nid, None)
        # Not one of ours.  Try to reach them directly on the sender's behalf.
        if await self._node.deliver_direct(to_nid, envelope):
            return True
        # Last resort: we may ourselves be behind a relay, or know the relay the
        # target uses.  Pass it along, one hop further, never back the way it
        # came.
        if hops < MAX_RELAY_HOPS:
            return await self._node.send_via_relay(to_nid, inner, hops + 1, exclude=via_conn)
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
    # Least loaded first, then freshest: a relay that is full is no use.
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
