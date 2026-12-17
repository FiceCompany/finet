"""Interface-aware address ranking: which of my IPs can another device reach?

A machine typically owns several IPv4 addresses at once: the real LAN card,
VMware/VirtualBox host-only switches, VPN tunnels (Radmin, Tailscale, WSL),
loopback.  Picking "the" address by enumeration order — or by the default
route, which a VPN often owns — is how a share link ends up pointing at an
address only the creator's own machine can reach.

This module asks the operating system which adapter owns each address and
ranks the adapters by how reachable they are for *other* devices:

* ``TIER_PHYSICAL``      — a real Ethernet/Wi-Fi card with a gateway: the
  address a phone on the same Wi-Fi needs;
* ``TIER_PHYSICAL_NO_GW``— a real card without a gateway (cable unplugged,
  no DHCP): plausible, but nothing routes to it;
* ``TIER_UNKNOWN``       — the OS says nothing about this address (the probe
  failed, or the address is not in the catalogue): *below* a known card, so a
  stale default route can never outrank an adapter we positively identified;
* ``TIER_TUNNEL``        — a VPN/tunnel adapter: only members of that VPN
  can reach it, and its address is not a LAN address at all;
* ``TIER_VIRTUAL``       — a VM/host-only switch: only this machine's own
  virtual machines live there;
* ``TIER_LOOPBACK``      — only this machine.

On Windows the catalogue comes from ``Get-NetIPConfiguration`` (PowerShell,
JSON, no admin rights needed).  Everywhere else — or when that probe fails —
the catalogue is built from ``socket`` alone: every address then shares
``TIER_UNKNOWN``, so their relative order is kept and only the caller's
heuristics (loopback last, private subnets first) decide.
"""
from __future__ import annotations

import json
import re
import socket
import subprocess
import sys
import threading
import time
from typing import NamedTuple, Optional, Tuple

TIER_PHYSICAL = 1
TIER_PHYSICAL_NO_GW = 2
TIER_UNKNOWN = 3
TIER_TUNNEL = 4
TIER_VIRTUAL = 5
TIER_LOOPBACK = 6

_VIRTUAL_RE = re.compile(
    r"(vmware|vmnet|virtualbox|virtual pc|virtual adapter|virtual ethernet|"
    r"hyper-?v|vethernet|wsl|docker|podman|tailscale|radmin|hamachi|zerotier|"
    r"wireguard|nordlynx|wintun|sing-tun|tunnel|tap-windows|\btun\b|\btap\b|"
    r"loopback|wi-fi direct|bluetooth|wan miniport|microsoft kernel debug|"
    r"host-only)",
    re.IGNORECASE,
)

_POWERSHELL = (
    '[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; '
    "$ErrorActionPreference='SilentlyContinue'; "
    "$out = Get-NetIPConfiguration | ForEach-Object { "
    "[PSCustomObject]@{ a=$_.InterfaceAlias; d=$_.InterfaceDescription; "
    "i=@($_.IPv4Address | ForEach-Object { $_.IPAddress }); "
    "g=@($_.IPv4DefaultGateway | ForEach-Object { $_.NextHop }) } }; "
    "ConvertTo-Json -InputObject @($out) -Compress -Depth 4"
)


class Adapter(NamedTuple):
    host: str
    alias: str
    description: str
    gateway: str


_lock = threading.Lock()
_cache: Tuple[Adapter, ...] = ()
_cached_at = 0.0
_refreshing = False
_CACHE_SECONDS = 20.0


def classify(alias: str, description: str, gateway: str) -> int:
    """Reachability tier for one adapter, from its name and gateway."""
    text = f"{alias or ''} {description or ''}"
    virtual = bool(_VIRTUAL_RE.search(text))
    if virtual:
        return TIER_TUNNEL if gateway else TIER_VIRTUAL
    return TIER_PHYSICAL if gateway else TIER_PHYSICAL_NO_GW


def _probe_windows() -> Tuple[Adapter, ...]:
    if sys.platform != "win32":
        return ()
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _POWERSHELL],
            capture_output=True,
            timeout=8,
            creationflags=creationflags,
        )
    except Exception:
        return ()
    try:
        data = json.loads((result.stdout or b"").decode("utf-8", "replace"))
    except Exception:
        return ()
    if isinstance(data, dict):
        data = [data]
    out = []
    for item in data or []:
        if not isinstance(item, dict):
            continue
        alias = str(item.get("a") or "")
        description = str(item.get("d") or "")
        gateways = [str(g) for g in (item.get("g") or []) if g]
        gateway = gateways[0] if gateways else ""
        hosts = item.get("i") or []
        if isinstance(hosts, str):
            hosts = [hosts]
        for host in hosts:
            host = str(host or "").strip()
            if host:
                out.append(Adapter(host, alias, description, gateway))
    return tuple(out)


def _probe_posix() -> Tuple[Adapter, ...]:
    """Enumerate local IPv4 interfaces on macOS/Linux without DNS or mDNS waits."""
    out = []
    if sys.platform == "darwin":
        try:
            res = subprocess.run(["ifconfig"], capture_output=True, timeout=2)
            text = (res.stdout or b"").decode("utf-8", "replace")
        except Exception:
            return ()
        iface = ""
        for line in text.splitlines():
            if line and not line[0].isspace():
                iface = line.split(":", 1)[0].strip()
                continue
            m = re.match(r"^\s+inet\s+(\d+\.\d+\.\d+\.\d+)\b", line)
            if m and iface:
                out.append(Adapter(m.group(1), iface, iface, ""))
        return tuple(out)
    if sys.platform.startswith("linux"):
        try:
            res = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True, timeout=2)
            text = (res.stdout or b"").decode("utf-8", "replace")
        except Exception:
            return ()
        for line in text.splitlines():
            m = re.match(r"^\d+:\s+([^\s:]+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)(?:/\d+)?\b", line)
            if m:
                iface, host = m.group(1), m.group(2)
                out.append(Adapter(host, iface, iface, ""))
        return tuple(out)
    return ()


def _probe_socket() -> Tuple[Adapter, ...]:
    """Fast local IPv4 probe using routing sockets (avoids .local mDNS stalls)."""
    hosts = []
    for target in (("8.8.8.8", 80), ("1.1.1.1", 80), ("10.255.255.255", 1)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(target)
                host = str(s.getsockname()[0] or "").strip()
                if host and host != "0.0.0.0" and host not in hosts:
                    hosts.append(host)
        except OSError:
            pass
    if sys.platform == "win32":
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                host = str(info[4][0])
                if host and host not in hosts:
                    hosts.append(host)
        except OSError:
            pass
    if not hosts:
        hosts.append("127.0.0.1")
    return tuple(Adapter(host, "", "", "") for host in hosts)


def _refresh_sync() -> Tuple[Adapter, ...]:
    """Run the probe now (may take seconds) and store its result."""
    global _cache, _cached_at
    found = _probe_windows() or (_probe_posix() if sys.platform != "win32" else ()) or _probe_socket()
    with _lock:
        _cache = found
        _cached_at = time.monotonic()
    return found


def _schedule_refresh() -> None:
    """Refresh the catalogue on a worker thread; one probe at a time."""
    global _refreshing
    with _lock:
        if _refreshing:
            return
        _refreshing = True

    def work() -> None:
        global _refreshing
        try:
            _refresh_sync()
        except Exception:  # noqa: BLE001 - a failed probe keeps the old data
            pass
        finally:
            with _lock:
                _refreshing = False

    threading.Thread(target=work, name="finet-netif", daemon=True).start()


def adapters(force: bool = False) -> Tuple[Adapter, ...]:
    """This machine's IPv4 addresses with adapter metadata.

    Never blocks: the Windows probe spawns PowerShell and takes seconds, and
    this is called from the asyncio network loop.  A stale cache is answered
    immediately while a background thread refreshes it; a cold cache falls
    back to the instant socket probe.  ``force=True`` runs the probe
    synchronously (startup and tests only).
    """
    global _cache, _cached_at
    with _lock:
        fresh = bool(_cache) and time.monotonic() - _cached_at < _CACHE_SECONDS
        cache = _cache
    if force:
        return _refresh_sync()
    if fresh:
        return cache
    _schedule_refresh()
    return cache or _probe_socket()


def rank_of(host: str) -> int:
    """Reachability tier of ``host``; unknown addresses stay believable.

    Unknown means "we have no adapter data for it" — a public address or a
    test fixture — and is deliberately ranked with the physical cards so that
    missing metadata never demotes a genuinely reachable address.  Link-local
    (169.254/16) is the exception: without a gateway nobody routes to it.
    """
    text = str(host or "").strip()
    if not text:
        return TIER_LOOPBACK
    if text in ("127.0.0.1", "::1", "localhost"):
        return TIER_LOOPBACK
    if text.startswith("169.254."):
        return TIER_VIRTUAL
    if text.startswith("fe80:"):
        return TIER_VIRTUAL
    for adapter in adapters():
        if adapter.host == text:
            return classify(adapter.alias, adapter.description, adapter.gateway)
    return TIER_UNKNOWN


def advertised_ipv4(fallback: str = "", limit: int = 4) -> Tuple[str, ...]:
    """The IPv4 addresses worth putting in a peer record, best dial first.

    The single default-route address is not enough: on a machine whose route
    belongs to a VPN it is the one address other devices on the real LAN
    cannot reach.  Every interface is offered, physical cards leading, with
    the caller's fallback kept even when the catalogue says nothing about it.
    """
    candidates = [(rank_of(a.host), a.host) for a in adapters() if a.host]
    out = []
    for _rank, host in sorted(candidates, key=lambda item: (item[0], item[1])):
        if host and host not in out and not host.startswith("127."):
            out.append(host)
    fallback = str(fallback or "").strip()
    if fallback and not fallback.startswith("127.") and fallback not in out:
        out.append(fallback)
    if not out and fallback:
        out.append(fallback)
    return tuple(out[:limit])


def local_ipv4s(include_loopback: bool = False) -> Tuple[str, ...]:
    """Non-blocking local IPv4 addresses without triggering hostname DNS/mDNS."""
    hosts = []
    for adapter in adapters():
        host = str(adapter.host or "").strip()
        if not host:
            continue
        if not include_loopback and host.startswith("127."):
            continue
        if host not in hosts:
            hosts.append(host)
    if not hosts:
        for adapter in _probe_socket():
            host = str(adapter.host or "").strip()
            if not host:
                continue
            if not include_loopback and host.startswith("127."):
                continue
            if host not in hosts:
                hosts.append(host)
    if not hosts and include_loopback:
        hosts.append("127.0.0.1")
    return tuple(hosts)


def local_ipv6() -> str:
    """Fast non-loopback, non-link-local IPv6 address via kernel route lookup."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as s:
            s.connect(("2001:4860:4860::8888", 80))
            ip = str(s.getsockname()[0] or "").split("%", 1)[0].strip()
            if ip and ip != "::1" and not ip.lower().startswith("fe80:") and not ip.startswith("::ffff:"):
                return ip
    except OSError:
        pass
    return ""