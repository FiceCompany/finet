"""Honest Fi.Net presence counters.

The settings panel used to print one number, "Fi.Net nodes", that was really a
count of *endpoints the DHT handed back*.  Those are not the same thing: a
single node announces under several keys (the global mesh, its own nID, every
room it joined), so ``get_peers`` returns the same machine once per key, plus
once more per address it advertised (public, LAN, a stale NAT mapping that has
not timed out yet).  A lone user therefore saw "3 узла", and a real peer could
show up twice.

Two numbers answer the question truthfully:

* **nodes** — machines we hold an authenticated Fi.Net connection to right now.
  The peer id is the nID, so this is a count of *people*, not addresses, and it
  cannot be inflated by extra advertisements;
* **addresses** — distinct ``(host, port)`` pairs the DHT has shown us within
  the freshness window.  Useful for diagnosis ("the DHT sees them but nothing
  connects"), never presented as a person count.

Keeping the arithmetic in one small pure function makes it testable without a
running DHT.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, Mapping


def live_node_ids(peers: Mapping[str, Any], self_id: str = "") -> list:
    """The nIDs of peers that are actually connected and alive.

    ``peers`` is :attr:`FinetNode.peers` — keyed by connection id, with the
    Fi.nID on the connection itself.  One person reachable over two links (a
    direct one and a relayed one) is *one* node, so the identity for counting
    is the connection's nID, not the key.  A stale connection that has been
    noticed as dead does not count: the panel promises "right now", not
    "recently".
    """
    live = set()
    for peer_id, connection in peers.items():
        if not peer_id or peer_id == self_id:
            continue
        if getattr(connection, "alive", True) is False:
            continue
        if isinstance(connection, Mapping):
            nid = str(connection.get("nid") or "")
        else:
            nid = str(getattr(connection, "nid", "") or "")
            if not nid:
                # Objects that are not PeerConnection (tests, older relays)
                # keep the identity in the profile dict the hello delivered.
                profile = getattr(connection, "profile", None)
                if isinstance(profile, Mapping):
                    nid = str(profile.get("nid") or "")
        nid = nid or str(peer_id)
        if nid == self_id:
            continue
        live.add(nid)
    return sorted(live)


def presence_counts(
    peers: Mapping[str, Any],
    dht: Mapping[str, Any] | None = None,
    self_id: str = "",
) -> Dict[str, int]:
    """What the Fi.Net panel may honestly print.

    ``nodes`` counts distinct live nIDs (a set, so two connections to the same
    person — the TCP one and a relayed one — are one node), ``addresses`` and
    ``addresses_recent`` come from the DHT snapshot.
    """
    dht = dht or {}
    nodes = sorted(set(live_node_ids(peers, self_id)))
    try:
        addresses = int(dht.get("finet_peers") or 0)
    except (TypeError, ValueError):
        addresses = 0
    try:
        recent = int(dht.get("finet_peers_recent") or 0)
    except (TypeError, ValueError):
        recent = 0
    return {
        "nodes": len(nodes),
        "addresses": max(0, addresses),
        "addresses_recent": max(0, min(recent, addresses)) if addresses else 0,
    }


def describes_someone_else(endpoints: Iterable[Iterable[Any]], own: Iterable[Iterable[Any]]) -> bool:
    """True when at least one endpoint is not one of ours.

    Used by the DHT recorder's tests and by the panel's "are we alone" wording.
    """
    owned = {(str(host), int(port)) for host, port in own if host and port}
    for host, port in endpoints:
        try:
            if (str(host), int(port)) not in owned:
                return True
        except (TypeError, ValueError):
            continue
    return False
