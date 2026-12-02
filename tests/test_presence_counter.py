"""The Fi.Net presence counter must count people, not addresses.

The reported bug: a lone user saw "3 узла Fi.Net" and a single peer could be
counted twice.  The old number was ``len(_finet_peers)`` — distinct
``(host, port)`` endpoints returned by ``get_peers``.  One node announces under
several keys (mesh, its own nID, each room) and can hold a stale NAT mapping,
so one machine produced several endpoints; the panel then called them nodes.

The panel now prints two numbers with two honest meanings:

* **nodes** — authenticated Fi.Net peers we are connected to right now (the
  peer id is the nID), de-duplicated, never including ourselves;
* **addresses** — distinct endpoints the DHT is advertising, for diagnosis.

Run:  PYTHONIOENCODING=utf-8 python tests/test_presence_counter.py
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.network.presence import describes_someone_else, live_node_ids, presence_counts  # noqa: E402

checks = 0
failed = 0


def check(condition: bool, label: str, detail: str = "") -> None:
    global checks, failed
    checks += 1
    if condition:
        print(f"  [ok] {label}")
    else:
        failed += 1
        print(f"  [FAIL] {label}" + (f" — {detail}" if detail else ""))


class Peer:
    """One live link.  The production shape is ``alive`` plus a profile whose
    ``nid`` came from the signed hello; the connection key is only the link."""

    def __init__(self, alive: bool = True, nid: str = "") -> None:
        self.alive = alive
        self.profile = {"nid": nid} if nid else {}


def test_nodes_are_identities() -> None:
    print("\n-- presence: a node is an nID, not an endpoint --")
    peers = {
        "conn-a": Peer(nid="nid-a"),
        "conn-b": Peer(nid="nid-b"),
        "conn-dead": Peer(alive=False, nid="nid-dead"),
    }
    alive = live_node_ids(peers, "self")
    check(sorted(alive) == ["nid-a", "nid-b"], "only live peers count", str(alive))
    check("nid-dead" not in alive, "a connection noticed as dead is dropped")

    # The DHT may hand back three addresses for one machine; the connected
    # peer list still holds one identity, so the panel shows one node.
    counts = presence_counts(peers, {"finet_peers": 3, "finet_peers_recent": 2}, "self")
    check(counts["nodes"] == 2, "two people are two nodes, not three addresses",
          str(counts))
    check(counts["addresses"] == 3, "the endpoint count is reported separately", str(counts))
    check(counts["addresses_recent"] == 2, "the fresh endpoint count survives", str(counts))


def test_self_never_counted() -> None:
    print("\n-- presence: we are never one of our own peers --")
    counts = presence_counts(
        {"conn-self": Peer(nid="self"), "conn-x": Peer(nid="nid-x")},
        {"finet_peers": 0},
        "self",
    )
    check(counts["nodes"] == 1, "our own nID is excluded", str(counts))
    # Two connections to the same person (TCP + relay) are still one node.
    pairs = {"conn-direct": Peer(nid="nid-a"), "conn-relay": Peer(nid="nid-a")}
    check(presence_counts(pairs, {}, "self")["nodes"] == 1,
          "two links to the same nID collapse to one node", str(pairs))
    # A link whose hello carried no nID still counts, keyed by the link id,
    # so an older peer is never silently invisible.
    legacy = {"conn-legacy": Peer()}
    check(presence_counts(legacy, {}, "self")["nodes"] == 1,
          "a link without an nID is counted by its id", str(legacy))


def test_dht_numbers_are_sane() -> None:
    print("\n-- presence: the DHT numbers cannot lie defensively --")
    counts = presence_counts({}, {"finet_peers": 0, "finet_peers_recent": 4}, "self")
    check(counts["nodes"] == 0 and counts["addresses"] == 0,
          "no addresses means no fresh addresses", str(counts))
    counts = presence_counts({}, {"finet_peers": -3, "finet_peers_recent": -1}, "self")
    check(counts["addresses"] == 0 and counts["addresses_recent"] == 0,
          "negative counters are clamped", str(counts))
    counts = presence_counts({}, {"finet_peers": 5, "finet_peers_recent": 9}, "self")
    check(counts["addresses_recent"] == 5,
          "a fresh count never exceeds the total", str(counts))
    counts = presence_counts({}, {"finet_peers": "7"}, "self")
    check(counts["addresses"] == 7, "string counters from a snapshot are parsed", str(counts))
    counts = presence_counts({}, {"finet_peers": "nonsense"}, "self")
    check(counts["addresses"] == 0, "junk counters fall back to zero", str(counts))


def test_dht_recorder_excludes_self() -> None:
    print("\n-- presence: our own announcement is filtered out --")
    own = [("203.0.113.9", 45001), ("192.168.0.5", 45001)]
    check(describes_someone_else([("203.0.113.9", 45001)], own) is False,
          "our own public endpoint is not somebody else")
    check(describes_someone_else([("198.51.100.4", 45001)], own) is True,
          "another machine on the same port is somebody else")
    check(describes_someone_else([("junk", "x")], own) is False,
          "a malformed endpoint is ignored rather than crashing")


def test_panel_wiring() -> None:
    print("\n-- presence: the panel renders both numbers --")
    from finet.ui.i18n import T

    text = T("conn_dht_detail", nodes=2, dht_nodes=41, finet=3, recent=2,
             sent=10, received=12, seeds=4, lookups=7)
    check("2" in text and "3" in text, "both the node and address counts appear", text)
    check("{nodes}" not in text and "{dht_nodes}" not in text,
          "every placeholder is filled", text)
    check("адрес" in text.lower() or "address" in text.lower(),
          "the endpoint count is labelled as addresses, not nodes", text)


def main() -> int:
    test_nodes_are_identities()
    test_self_never_counted()
    test_dht_numbers_are_sane()
    test_dht_recorder_excludes_self()
    test_panel_wiring()
    print(f"\n{checks - failed}/{checks} checks passed")
    print("RESULT: PASS" if not failed else "RESULT: FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
