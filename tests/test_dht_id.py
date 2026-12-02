"""BEP 42 node ids: without them the public Mainline DHT ignores us entirely.

The regression this pins: the rendezvous minted a *random* node id, and every
mainstream DHT node (BEP 42 is mandatory in practice) silently dropped its
queries — no tokens, therefore no announce_peer, therefore nobody could ever
find a Fi.Net node through Mainline DHT no matter how long both sides waited.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_dht_id.py
"""
from __future__ import annotations

import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, HERE)

os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from finet.network.mainline_dht import (  # noqa: E402
    MainlineRendezvous,
    _crc32c,
    bep42_node_id,
    verify_node_id,
)

cond = True


def check(ok: bool, message: str, detail: object = "") -> None:
    global cond
    print(("  ok   " if ok else "  FAIL ") + message + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        cond = False


def test_crc32c() -> None:
    print("CRC-32C (Castagnoli)")
    # The standard check value: "123456789" -> 0xE3069283.  If this is wrong,
    # every derived id is wrong and strict nodes reject all of them.
    check(_crc32c(b"123456789") == 0xE3069283,
          "the standard CRC-32C check value matches", hex(_crc32c(b"123456789")))
    check(_crc32c(b"") == 0, "the empty input is the identity", hex(_crc32c(b"")))


def test_generated_id() -> None:
    print("generated ids")
    nid = bep42_node_id("1.2.3.4", r=5)
    check(nid is not None and len(nid) == 20, "an id is 20 bytes", len(nid or b""))
    assert nid is not None
    check(nid[19] == 5, "the last byte carries r", nid[19])
    check(verify_node_id(nid, "1.2.3.4"), "the id verifies for its own address")
    check(not verify_node_id(nid, "5.6.7.8"), "and does not verify for another")
    check(bep42_node_id("not-an-ip") is None, "a non-address has no id")
    check(bep42_node_id("2001:db8::1") is None, "IPv6 is out of scope here")

    # The first 21 bits must equal the first 21 bits of the CRC32C the
    # reference formula prescribes (masked IP with r folded into byte 0).
    masked = bytearray(bytes([1, 2, 3, 4]))
    masked[0] = (masked[0] & 0x03) | (5 << 5)
    masked[1] &= 0x0F
    masked[2] &= 0x3F
    c = _crc32c(bytes(masked))
    check(nid[0] == ((c >> 24) & 0xFF) and nid[1] == ((c >> 16) & 0xFF)
          and (nid[2] & 0xF8) == ((c >> 8) & 0xF8),
          "the first 21 bits are the CRC32C prefix", (nid[:3].hex(), hex(c)))

    # Local sources are exempt, like the reference clients do it.
    local = bep42_node_id("8.8.8.8")
    assert local is not None
    check(verify_node_id(local, "192.168.1.40"), "LAN sources are exempt from the check")


def test_adoption() -> None:
    print("id adoption")
    rv = MainlineRendezvous(on_peers=lambda peers, ih=b"": None)
    check(not verify_node_id(rv.node_id, "203.0.113.5"),
          "a fresh rendezvous starts with a random id")
    rv._registered[b"x"] = 0
    rv._due[b"x"] = 12345.0
    rv._maybe_adopt_ip("203.0.113.5")
    check(verify_node_id(rv.node_id, "203.0.113.5"),
          "learning the external IP re-mints a compliant id", rv.node_id[:6].hex())
    check(rv._id_ip == "203.0.113.5", "the minted-for address is remembered", rv._id_ip)
    check(rv._due[b"x"] == 0.0, "and the keys are due at once under the new id")
    before = rv.node_id
    rv._maybe_adopt_ip("203.0.113.5")
    check(rv.node_id == before, "the same address does not re-mint")
    # Even with the memory cleared, an id that already verifies for the
    # address is kept — no identity churn, no re-announce storm.
    rv._id_ip = ""
    rv._maybe_adopt_ip("203.0.113.5")
    check(rv.node_id == before, "an already-valid id is never churned")

    # A moved address (DHCP, VPN change) re-mints again.
    rv._maybe_adopt_ip("198.51.100.9")
    check(rv.node_id != before and verify_node_id(rv.node_id, "198.51.100.9"),
          "a changed external address re-mints")

    # An explicitly supplied id is authoritative and never rewritten.
    fixed = bep42_node_id("9.9.9.9", r=2)
    assert fixed is not None
    rv2 = MainlineRendezvous(on_peers=lambda peers, ih=b"": None, node_id=fixed)
    rv2._maybe_adopt_ip("203.0.113.5")
    check(rv2.node_id == fixed, "an explicit id is never touched", rv2.node_id[:6].hex())

    # Nothing here needs a network or a running loop.
    check(isinstance(threading.Lock(), threading.Lock), "sanity")


def main() -> None:
    test_crc32c()
    test_generated_id()
    test_adoption()
    print()
    print("RESULT: " + ("PASS" if cond else "FAIL"))
    if not cond:
        sys.exit(1)


if __name__ == "__main__":
    main()