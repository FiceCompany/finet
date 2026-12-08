"""UPnP IGD port mapping: let a Fi.Drop link reach past the home router.

A phone on mobile data cannot dial a private address, so when the router
offers UPnP we ask it to forward one TCP port to this machine and publish
that public address as a second link.  Routers behind carrier-grade NAT are
detected (external address differs from the STUN mapping) and skipped: a
forwarded port on a CGNAT uplink is unreachable and would only promise what
it cannot deliver.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import random
import socket
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

SSDP_GROUP = ("239.255.255.250", 1900)
SSDP_ST = "urn:schemas-upnp-org:device:InternetGatewayDevice:1"
SSDP_TARGETS = (
    SSDP_ST,
    "urn:schemas-upnp-org:device:InternetGatewayDevice:2",
    "urn:schemas-upnp-org:service:WANIPConnection:1",
)
LEASE_SECONDS = 3600
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
#: Ranges a router can report as its "WAN" address while being behind another
#: NAT.  Documentation ranges (TEST-NET) are deliberately *not* listed: they are
#: never assigned to a real uplink, and tests use them as stand-in public IPs.
_NON_PUBLIC_V4 = tuple(
    ipaddress.ip_network(net)
    for net in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
        "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
        "224.0.0.0/4", "240.0.0.0/4",
    )
)


def _is_public_ipv4(ip: str) -> bool:
    """True only when ``ip`` is a publicly routable IPv4 address."""
    try:
        addr = ipaddress.ip_address(str(ip or "").strip())
    except ValueError:
        return False
    if not isinstance(addr, ipaddress.IPv4Address):
        return False
    return not any(addr in net for net in _NON_PUBLIC_V4)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def discover_igd(timeout: float = 1.6) -> Optional[str]:
    """The LOCATION url of the first router that answers the SSDP search."""
    if os.environ.get("FINET_NO_UPNP", "").strip():
        return None
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.35)
    local_ip = _internal_client()
    if local_ip and not local_ip.startswith("127."):
        try:
            sock.bind((local_ip, 0))
        except OSError:
            pass
    try:
        for st in SSDP_TARGETS:
            request = (
                "M-SEARCH * HTTP/1.1\r\n"
                f"HOST: {SSDP_GROUP[0]}:{SSDP_GROUP[1]}\r\n"
                'MAN: "ssdp:discover"\r\n'
                "MX: 1\r\n"
                f"ST: {st}\r\n\r\n"
            ).encode("ascii")
            sock.sendto(request, SSDP_GROUP)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, _addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            for line in data.decode("utf-8", "replace").splitlines():
                name, _, value = line.partition(":")
                if name.strip().lower() == "location" and value.strip():
                    return value.strip()
    except OSError:
        return None
    finally:
        sock.close()
    return None


def _fetch(url: str, timeout: float = 2.0) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.read(1_000_000)


def _parse(data: bytes) -> Optional[ET.Element]:
    """Router XML is untrusted: refuse DTDs outright (entity expansion)."""
    lowered = data.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:
        return None
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        return None


def control_url(location: str) -> Optional[Tuple[str, str]]:
    """(control URL, service namespace) of the WAN connection service."""
    try:
        root = _parse(_fetch(location))
    except Exception:
        return None
    if root is None:
        return None
    for service in root.iter():
        if _local_tag(service.tag) != "service":
            continue
        kind = ""
        control = ""
        for field in service:
            tag = _local_tag(field.tag)
            if tag == "serviceType":
                kind = (field.text or "").strip()
            elif tag == "controlURL":
                control = (field.text or "").strip()
        if not control or "WANIPConnection" not in kind and "WANPPPConnection" not in kind:
            continue
        if control.startswith("http://") or control.startswith("https://"):
            return control, kind
        return urllib.parse.urljoin(location, control), kind
    return None


def _soap(control: str, service: str, action: str, fields: str) -> Optional[ET.Element]:
    body = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f"<s:Body><u:{action} xmlns:u=\"{service}\">{fields}</u:{action}>"
        "</s:Body></s:Envelope>"
    ).encode("utf-8")
    request = urllib.request.Request(
        control,
        data=body,
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"{service}#{action}"',
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=2.5) as response:
            return _parse(response.read(1_000_000))
    except Exception:
        return None


def external_address(control: str, service: str) -> str:
    reply = _soap(control, service, "GetExternalIPAddress", "")
    if reply is None:
        return ""
    for node in reply.iter():
        if _local_tag(node.tag) == "NewExternalIPAddress":
            return (node.text or "").strip()
    return ""


def _internal_client() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"


#: NAT-PMP lives on this UDP port of the default gateway (RFC 6886).
NATPMP_PORT = 5351
#: Mapping lifetime we ask for, matching the UPnP lease.
NATPMP_LIFETIME = LEASE_SECONDS


def _gateway_candidates() -> List[str]:
    """Where a NAT-PMP gateway may be, best guess first.

    NAT-PMP has no discovery at all — the client must know the gateway
    address — so the list is built from what we can read: the SSDP answer's
    host (routers often run both), the default-route address, and ``.1`` of the
    local subnet, which is where consumer routers almost always live.
    """
    hosts: List[str] = []
    location = discover_igd(timeout=1.0)
    if location:
        host = urllib.parse.urlsplit(location).hostname or ""
        if host:
            hosts.append(host)
    # ``.1`` of every local subnet, not only of the default route: on a machine
    # running WSL or a VPN the default route belongs to a virtual switch, and
    # the real home router is behind a different interface.
    locals_: List[str] = []
    try:
        _name, _aliases, addresses = socket.gethostbyname_ex(socket.gethostname())
        locals_.extend(addresses)
    except OSError:
        pass
    locals_.append(_internal_client())
    for local in locals_:
        if local and ":" not in local and not local.startswith("127."):
            gateway = local.rsplit(".", 1)[0] + ".1"
            if gateway not in hosts:
                hosts.append(gateway)
    out: List[str] = []
    for host in hosts:
        if host and host not in out:
            out.append(host)
    return out


def _natpmp_request(host: str, payload: bytes, expect: int, timeout: float = 1.0) -> Optional[bytes]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(payload, (host, NATPMP_PORT))
        data, _addr = sock.recvfrom(64)
    except OSError:
        return None
    finally:
        sock.close()
    if len(data) < expect or data[0] != 0:
        return None
    if data[1] != (payload[1] | 0x80):
        return None
    # Result code 0 means "success" for NAT-PMP versions 0/1 (2-byte big-endian).
    return data if int.from_bytes(data[2:4], "big") == 0 else None


def natpmp_external_address(host: str) -> str:
    """The router's own WAN address, asked over NAT-PMP."""
    reply = _natpmp_request(host, bytes((0, 0)), expect=12)
    if reply is None or len(reply) < 12:
        return ""
    return socket.inet_ntoa(reply[8:12])


def natpmp_map_port(local_port: int, stun_ip: str = "") -> Optional[Tuple[str, str, str, int]]:
    """Forward ``local_port`` with NAT-PMP/PCP-lite instead of UPnP.

    Many ISP routers (Fritz!Box, most CPE from European ISPs) speak NAT-PMP and
    never answer SSDP, so without this the "other networks" link simply never
    appeared even though the router would have obliged.  The mapping is for TCP
    only, one port, and it expires with the lease.
    """
    for host in _gateway_candidates():
        public = natpmp_external_address(host)
        if not public or not _is_public_ipv4(public):
            continue
        if stun_ip and public != stun_ip:
            logger.debug("drop wan: CGNAT uplink (%s != %s) on %s", public, stun_ip, host)
            continue
        for ext_port in (local_port, random.randint(40000, 65000)):
            request = (
                bytes((0, 2)) + b"\x00\x00" + local_port.to_bytes(2, "big")
                + ext_port.to_bytes(2, "big") + NATPMP_LIFETIME.to_bytes(4, "big")
            )
            reply = _natpmp_request(host, request, expect=16)
            if reply is None:
                continue
            mapped = int.from_bytes(reply[10:12], "big") or ext_port
            return f"natpmp://{host}?local={int(local_port)}", "natpmp", public, mapped
    return None


def map_port(local_port: int, stun_ip: str = "") -> Optional[Tuple[str, str, str, int]]:
    """Forward ``local_port`` on the router.

    Two protocols, in order of politeness: UPnP IGD (self-describing, no fixed
    address) and then NAT-PMP (what ISP-supplied routers usually speak).  Both
    are asked for a TCP-only, single-port, expiring lease.

    Returns ``(control url, service namespace, public ip, external port)`` or
    ``None`` when neither router answers, the uplink is CGNAT, or the mapping is
    refused.  The caller owns the lease and must call
    :func:`unmap_port` when the listening socket closes.
    """
    location = discover_igd()
    found = control_url(location) if location else None
    if not found:
        # No UPnP router (or none that answered): try the protocol the ISPs'
        # own boxes speak before giving up on a cross-network link.
        return natpmp_map_port(local_port, stun_ip)
    control, service = found
    public = external_address(control, service)
    if not public:
        return natpmp_map_port(local_port, stun_ip)
    if not _is_public_ipv4(public):
        logger.debug("drop wan: non-public/CGNAT gateway IP (%s), skipping", public)
        return None
    if stun_ip and public != stun_ip:
        logger.debug("drop wan: CGNAT uplink (%s != %s), skipping", public, stun_ip)
        return None
    client = _internal_client()
    for ext_port in (local_port, random.randint(40000, 65000)):
        fields = (
            "<NewRemoteHost></NewRemoteHost>"
            f"<NewExternalPort>{ext_port}</NewExternalPort>"
            "<NewProtocol>TCP</NewProtocol>"
            f"<NewInternalPort>{local_port}</NewInternalPort>"
            f"<NewInternalClient>{client}</NewInternalClient>"
            "<NewEnabled>1</NewEnabled>"
            "<NewPortMappingDescription>Fi.Drop</NewPortMappingDescription>"
            f"<NewLeaseDuration>{LEASE_SECONDS}</NewLeaseDuration>"
        )
        if _soap(control, service, "AddPortMapping", fields) is not None:
            return control, service, public, ext_port
    # UPnP answered but refused the mapping; NAT-PMP may still agree.
    return natpmp_map_port(local_port, stun_ip)


def unmap_port(mapping: Tuple[str, str, str, int]) -> None:
    control, service, _public, ext_port = mapping
    if service == "natpmp":
        parsed = urllib.parse.urlsplit(control)
        host = parsed.hostname or ""
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            local_port = int((qs.get("local") or [ext_port])[0])
        except (TypeError, ValueError):
            local_port = int(ext_port)
        if host and local_port > 0:
            request = (
                bytes((0, 2)) + b"\x00\x00" + local_port.to_bytes(2, "big")
                + b"\x00\x00" + b"\x00\x00\x00\x00"
            )
            _natpmp_request(host, request, expect=16)
        return
    _soap(
        control,
        service,
        "DeletePortMapping",
        f"<NewRemoteHost></NewRemoteHost><NewExternalPort>{ext_port}</NewExternalPort>"
        "<NewProtocol>TCP</NewProtocol>",
    )