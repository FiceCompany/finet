"""Interface ranking: the link must name an address other devices can reach.

The drop link used to work only on the machine that created it: the QR host
came out as a VMware host-only address (192.168.x.1) and the drop code named
nothing but loopback and a VPN tunnel address, because "the local address" was
taken to be the default-route one.  These checks pin the fix: adapter
classification by name/gateway, the reachability tiers, and the ordered
address list that goes into a peer record.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_netif.py
"""
from __future__ import annotations

import os
import sys
import time
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, HERE)

os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from finet.network import netif  # noqa: E402

cond = True


def check(ok: bool, message: str, detail: object = "") -> None:
    global cond
    print(("  ok   " if ok else "  FAIL ") + message + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        cond = False


def test_classification() -> None:
    print("adapter classification")
    physical = netif.classify("Ethernet", "Realtek Gaming 2.5GbE Family Controller", "192.168.1.1")
    check(physical == netif.TIER_PHYSICAL, "a LAN card with a gateway is physical", physical)

    wifi_down = netif.classify("Беспроводная сеть", "Intel(R) Wi-Fi 6E AX210", "")
    check(wifi_down == netif.TIER_PHYSICAL_NO_GW,
          "a real card without a gateway is plausible but unrouteable", wifi_down)

    vmware = netif.classify("VMware Network Adapter VMnet8",
                            "VMware Virtual Ethernet Adapter for VMnet8", "")
    check(vmware == netif.TIER_VIRTUAL,
          "a VMware host-only switch is virtual", vmware)

    hyper = netif.classify("vEthernet (WSL)", "Hyper-V Virtual Ethernet Adapter", "")
    check(hyper == netif.TIER_VIRTUAL, "Hyper-V/WSL is virtual", hyper)

    radmin = netif.classify("Radmin VPN", "Famatech Radmin VPN Ethernet Adapter", "26.0.0.1")
    check(radmin == netif.TIER_TUNNEL, "a VPN adapter is a tunnel", radmin)

    tun = netif.classify("happ-tun", "sing-tun Tunnel", "172.18.0.2")
    check(tun == netif.TIER_TUNNEL, "a tun/tunnel adapter is a tunnel", tun)

    loopback = netif.classify("Loopback Pseudo-Interface 1", "Microsoft KM-TEST Loopback Adapter", "")
    check(loopback == netif.TIER_VIRTUAL, "a loopback adapter is not a LAN card", loopback)


def test_rank_of() -> None:
    print("reachability tiers")
    fake = (
        netif.Adapter("192.168.1.40", "Ethernet", "Realtek Gaming 2.5GbE Family Controller", "192.168.1.1"),
        netif.Adapter("172.18.0.1", "happ-tun", "sing-tun Tunnel", "172.18.0.2"),
        netif.Adapter("192.168.44.1", "VMware Network Adapter VMnet8",
                      "VMware Virtual Ethernet Adapter for VMnet8", ""),
    )
    with mock.patch.object(netif, "adapters", return_value=fake):
        check(netif.rank_of("192.168.1.40") == netif.TIER_PHYSICAL, "the LAN card ranks first-tier")
        check(netif.rank_of("172.18.0.1") == netif.TIER_TUNNEL, "the tunnel is demoted")
        check(netif.rank_of("192.168.44.1") == netif.TIER_VIRTUAL, "the VM switch is demoted")
        check(netif.rank_of("203.0.113.9") == netif.TIER_UNKNOWN,
              "an unknown address stays believable (public, test fixtures)")
        check(netif.rank_of("127.0.0.1") == netif.TIER_LOOPBACK, "loopback is last")
        check(netif.rank_of("169.254.13.20") == netif.TIER_VIRTUAL,
              "link-local is only reachable on a direct wire")
        check(netif.rank_of("") == netif.TIER_LOOPBACK, "an empty host is not a target")
        check(netif.TIER_PHYSICAL < netif.TIER_TUNNEL < netif.TIER_VIRTUAL < netif.TIER_LOOPBACK,
              "the tiers order real LAN, then VPN, then VM switches, then loopback")


def test_advertised() -> None:
    print("advertised addresses")
    fake = (
        netif.Adapter("192.168.44.1", "VMware Network Adapter VMnet8",
                      "VMware Virtual Ethernet Adapter for VMnet8", ""),
        netif.Adapter("172.18.0.1", "happ-tun", "sing-tun Tunnel", "172.18.0.2"),
        netif.Adapter("192.168.1.40", "Ethernet", "Realtek Gaming 2.5GbE Family Controller", "192.168.1.1"),
    )
    with mock.patch.object(netif, "adapters", return_value=fake):
        hosts = netif.advertised_ipv4("172.18.0.1")
        check(hosts and hosts[0] == "192.168.1.40",
              "the real LAN card leads the record", str(hosts))
        check("172.18.0.1" in hosts and "192.168.44.1" in hosts,
              "the other interfaces are still offered", str(hosts))
        check(len(hosts) <= 4, "the record stays bounded", str(len(hosts)))
        check(all(not h.startswith("127.") for h in hosts), "loopback is not advertised to peers")

        only_fallback = netif.advertised_ipv4("10.9.9.9")
        check("10.9.9.9" in only_fallback,
              "a fallback address survives even when the catalogue says nothing of it",
              str(only_fallback))

    with mock.patch.object(netif, "adapters", return_value=()):
        empty = netif.advertised_ipv4("10.9.9.9")
        check(empty == ("10.9.9.9",), "without any catalogue the fallback is the answer", str(empty))
        check(netif.advertised_ipv4("") == (), "no addresses, no record", str(netif.advertised_ipv4("")))


def test_probe_fallback() -> None:
    """The real probe must not crash and must return self-consistent data."""
    print("live probe")
    with mock.patch.object(netif, "_probe_windows", return_value=()):
        netif._cache = ()
        netif._cached_at = 0.0
        found = netif.adapters(force=True)
        check(isinstance(found, tuple), "the fallback probe returns a tuple", type(found).__name__)
        check(all(isinstance(a, netif.Adapter) and a.host for a in found),
              "every entry has an address", str(found))
    with mock.patch.object(netif, "_probe_windows", return_value=()):
        # degraded: whatever happens, rank_of must answer
        check(netif.rank_of("127.0.0.1") == netif.TIER_LOOPBACK,
              "ranking still works when every probe fails")


def test_never_blocks() -> None:
    """The PowerShell probe takes seconds and must never run on a caller's thread.

    This is a regression: the synchronous probe used to run inside the asyncio
    network loop every cache miss, freezing message routing for seconds.
    """
    print("non-blocking reads")
    slow_ran = []
    scheduled = []

    def slow_probe():
        slow_ran.append(1)
        return ()

    fixture = (netif.Adapter("10.1.2.3", "Ethernet", "Realtek", "10.1.2.1"),)
    netif._cache = ()
    netif._cached_at = 0.0
    with mock.patch.object(netif, "_probe_windows", side_effect=slow_probe), \
            mock.patch.object(netif, "_schedule_refresh", side_effect=lambda: scheduled.append(1)), \
            mock.patch.object(netif, "_probe_socket", return_value=fixture):
        found = netif.adapters()
    check(found == fixture, "a cold cache answers from the instant socket probe", str(found))
    check(not slow_ran, "the slow probe did NOT run on the caller's thread", str(slow_ran))
    check(bool(scheduled), "a background refresh was scheduled", str(scheduled))

    # A stale cache is served immediately, never re-probed inline.
    slow_ran.clear()
    scheduled.clear()
    netif._cache = fixture
    netif._cached_at = 0.0  # stale
    with mock.patch.object(netif, "_probe_windows", side_effect=slow_probe), \
            mock.patch.object(netif, "_schedule_refresh", side_effect=lambda: scheduled.append(1)):
        found = netif.adapters()
    check(found == fixture, "a stale cache is answered immediately", str(found))
    check(not slow_ran and bool(scheduled),
          "staleness schedules a refresh instead of blocking")

    # force=True stays synchronous — that is what startup and tests want.
    slow_ran.clear()
    with mock.patch.object(netif, "_probe_windows", side_effect=slow_probe), \
            mock.patch.object(netif, "_probe_socket", return_value=fixture):
        found = netif.adapters(force=True)
    check(bool(slow_ran), "force=True still probes synchronously", str(slow_ran))

    # A fresh cache answers without touching anything.
    slow_ran.clear()
    scheduled.clear()
    netif._cache = fixture
    netif._cached_at = time.monotonic()
    with mock.patch.object(netif, "_probe_windows", side_effect=slow_probe), \
            mock.patch.object(netif, "_schedule_refresh", side_effect=lambda: scheduled.append(1)):
        found = netif.adapters()
    check(found == fixture and not slow_ran and not scheduled,
          "a fresh cache is answered without any probe")
    netif._cache = ()
    netif._cached_at = 0.0


def test_no_hostname_dns_on_posix() -> None:
    """macOS/Linux probes must never resolve socket.gethostname() synchronously."""
    import socket as _sock
    orig_getaddrinfo = _sock.getaddrinfo

    def guarded_getaddrinfo(host, *args, **kwargs):
        if host == _sock.gethostname():
            raise AssertionError(f"blocking getaddrinfo({host!r}) called on POSIX")
        return orig_getaddrinfo(host, *args, **kwargs)

    for fake_plat in ("darwin", "linux"):
        with mock.patch.object(netif.sys, "platform", fake_plat), \
                mock.patch.object(_sock, "getaddrinfo", side_effect=guarded_getaddrinfo):
            netif._cache = ()
            netif._cached_at = 0.0
            sock_res = netif._probe_socket()
            check(bool(sock_res), f"{fake_plat} _probe_socket returns endpoints without hostname DNS")
            ipv4s = netif.local_ipv4s(include_loopback=True)
            check(bool(ipv4s), f"{fake_plat} local_ipv4s avoids hostname DNS")
            ipv6 = netif.local_ipv6()
            check(isinstance(ipv6, str), f"{fake_plat} local_ipv6 avoids hostname DNS")
    netif._cache = ()
    netif._cached_at = 0.0


def main() -> None:
    test_classification()
    test_rank_of()
    test_advertised()
    test_probe_fallback()
    test_never_blocks()
    test_no_hostname_dns_on_posix()
    print()
    print("RESULT: " + ("PASS" if cond else "FAIL"))
    if not cond:
        sys.exit(1)


if __name__ == "__main__":
    main()