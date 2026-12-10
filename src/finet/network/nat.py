"""Automatic port forwarding so a home connection can accept inbound peers.

Discovery is only half of "talk to anyone, anywhere".  The other half is
*reachability*: a node behind a typical home router can dial out but cannot be
dialled, so the worldwide mesh silently degrades into a set of one-way links
and two users behind different routers can never form a session.  STUN tells a
node what its public address *looks like*, but nothing about it makes that
address actually route back.

This module closes that gap using only the standard library.  It asks the local
gateway to forward the Fi.Net TCP port, trying the two protocols that consumer
routers actually implement:

* **UPnP IGD** — SSDP discovery, then ``AddPortMapping`` over SOAP.  Supported
  by the large majority of home routers and, importantly, the mapping is
  *leased* and can be removed cleanly on exit.
* **NAT-PMP** (RFC 6886) — a two-packet UDP exchange with the gateway.  Found on
  Apple routers and a long tail of others.

Both are best-effort.  Managed networks, corporate firewalls and carrier-grade
NAT frequently expose neither, and no client-side trick can change that — in
those cases Fi.Net still works outbound and over IPv6, which needs no mapping
at all.  The result of every attempt is reported back so the UI can say plainly
whether the node is reachable rather than leaving the user guessing.
"""
from __future__ import annotations

import ctypes
import ipaddress
import logging
import re
import socket
import struct
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger("finet.nat")

#: SSDP multicast endpoint used by every UPnP device.
SSDP_ADDR = "239.255.255.250"
SSDP_PORT = 1900

#: NAT-PMP is defined on this UDP port.
NATPMP_PORT = 5351

#: Service types worth asking for, most specific first.
_IGD_SERVICES = (
    "urn:schemas-upnp-org:service:WANIPConnection:2",
    "urn:schemas-upnp-org:service:WANIPConnection:1",
    "urn:schemas-upnp-org:service:WANPPPConnection:1",
)

#: A gateway description document is a few KB; anything larger is not one.
_MAX_XML_BYTES = 256 * 1024

_DESCRIPTION = "Fi.Net"


@dataclass
class PortMapping:
    """Outcome of a port-forwarding attempt."""

    ok: bool = False
    method: str = ""            # "upnp" | "natpmp" | ""
    internal_port: int = 0
    external_port: int = 0
    external_ip: str = ""
    lifetime: int = 0           # seconds; 0 means "until removed"
    error: str = ""
    extra: Dict[str, str] = field(default_factory=dict)

    def summary(self) -> str:
        if not self.ok:
            return self.error or "no port mapping"
        return f"{self.method}: {self.external_ip}:{self.external_port} -> {self.internal_port}"


# ---------------------------------------------------------------------------
# Gateway discovery
# ---------------------------------------------------------------------------
def _local_ipv4() -> str:
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 80))
            return probe.getsockname()[0]
        finally:
            probe.close()
    except OSError:
        return ""


class _MIB_IPFORWARDROW(ctypes.Structure):
    _fields_ = [
        ("dwForwardDest", ctypes.c_ulong),
        ("dwForwardMask", ctypes.c_ulong),
        ("dwForwardPolicy", ctypes.c_ulong),
        ("dwForwardNextHop", ctypes.c_ulong),
        ("dwForwardIfIndex", ctypes.c_ulong),
        ("dwForwardType", ctypes.c_ulong),
        ("dwForwardProto", ctypes.c_ulong),
        ("dwForwardAge", ctypes.c_ulong),
        ("dwForwardNextHopAS", ctypes.c_ulong),
        ("dwForwardMetric1", ctypes.c_ulong),
        ("dwForwardMetric2", ctypes.c_ulong),
        ("dwForwardMetric3", ctypes.c_ulong),
        ("dwForwardMetric4", ctypes.c_ulong),
        ("dwForwardMetric5", ctypes.c_ulong),
    ]


def _windows_default_routes() -> List[Tuple[str, int]]:
    """Return ``(next_hop, metric)`` for every default route, cheapest first.

    Parsing ``ipconfig`` would break on every non-English Windows, so the
    routing table is queried directly instead.  All default routes are kept
    rather than just the first: a VPN adapter commonly owns the lowest-metric
    default route, and its "gateway" is not the router that actually performs
    NAT for this machine.
    """
    try:
        iphlpapi = ctypes.WinDLL("iphlpapi.dll")  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return []
    routes: List[Tuple[str, int]] = []
    try:
        size = ctypes.c_ulong(0)
        # First call sizes the buffer; the reported error is expected.
        iphlpapi.GetIpForwardTable(None, ctypes.byref(size), False)
        if size.value <= 0:
            return []
        buffer = ctypes.create_string_buffer(size.value)
        if iphlpapi.GetIpForwardTable(buffer, ctypes.byref(size), False) != 0:
            return []
        # The table is a DWORD count followed by that many rows.
        count = ctypes.c_ulong.from_buffer(buffer).value
        row_size = ctypes.sizeof(_MIB_IPFORWARDROW)
        base = ctypes.addressof(buffer) + ctypes.sizeof(ctypes.c_ulong)
        for index in range(count):
            row = _MIB_IPFORWARDROW.from_address(base + index * row_size)
            # A default route has destination 0.0.0.0 and a real next hop.
            if row.dwForwardDest == 0 and row.dwForwardNextHop:
                hop = socket.inet_ntoa(struct.pack("<L", row.dwForwardNextHop))
                metric = int(row.dwForwardMetric1 or 0)
                if (hop, metric) not in routes:
                    routes.append((hop, metric))
    except Exception as exc:  # noqa: BLE001 - best effort only
        logger.debug("default route lookup failed: %s", exc)
    routes.sort(key=lambda item: item[1])
    return routes


def gateway_candidates() -> List[str]:
    """Ordered list of addresses that might be the NAT-ing router.

    On-link default routes come first (a NAT-PMP/UPnP gateway must be directly
    reachable), then the conventional router addresses on our own subnet.
    """
    local = _local_ipv4()
    candidates: List[str] = []

    def add(address: str) -> None:
        if address and address != local and address not in candidates:
            candidates.append(address)

    routes = _windows_default_routes()
    if local:
        try:
            subnet = ipaddress.IPv4Network(f"{local}/24", strict=False)
        except ValueError:
            subnet = None
        for hop, _metric in routes:
            if subnet is not None:
                try:
                    if ipaddress.IPv4Address(hop) in subnet:
                        add(hop)
                except ValueError:
                    continue
    for hop, _metric in routes:
        add(hop)
    local_ips: List[str] = []
    if local:
        local_ips.append(local)
    try:
        from finet.network import netif

        for ip in netif.advertised_ipv4(local):
            if ip not in local_ips:
                local_ips.append(ip)
    except Exception:
        pass
    for lip in local_ips:
        try:
            subnet = ipaddress.IPv4Network(f"{lip}/24", strict=False)
        except ValueError:
            subnet = None
        if subnet is not None:
            for offset in (1, 254, 2, 100):
                add(str(subnet.network_address + offset))
    return candidates


def default_gateway() -> str:
    """Best-effort IPv4 address of the local router."""
    candidates = gateway_candidates()
    return candidates[0] if candidates else ""


# ---------------------------------------------------------------------------
# NAT-PMP (RFC 6886)
# ---------------------------------------------------------------------------
def _natpmp_map_payload(opcode: int, port: int, lifetime: int) -> bytes:
    """Build an RFC 6886 map request.

    Layout: version(1) opcode(1) reserved(2) internal port(2)
    suggested external port(2) lifetime(4) — the suggested port is easy to
    forget and a short packet makes the gateway silently ignore the request.
    """
    return b"\x00" + bytes([opcode]) + struct.pack("!HHHI", 0, int(port), int(port), max(0, int(lifetime)))


def _natpmp_request(sock: socket.socket, gateway: str, payload: bytes, expect_opcode: int) -> Optional[bytes]:
    try:
        sock.sendto(payload, (gateway, NATPMP_PORT))
    except OSError:
        return None
    deadline = time.monotonic() + 1.5
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            sock.settimeout(remaining)
            data, _addr = sock.recvfrom(512)
        except (socket.timeout, OSError):
            return None
        # Response: version, opcode, result code, seconds since epoch, then body.
        if len(data) >= 8 and data[0] == 0 and data[1] == expect_opcode:
            if data[2] != 0:
                return None
            return data


def _natpmp_map_one(gateway: str, port: int, protocol: str, lifetime: int) -> PortMapping:
    opcode = 2 if protocol.upper() == "TCP" else 1  # 1 = UDP, 2 = TCP
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("0.0.0.0", 0))
        # Step 1: external address request (opcode 0) — also proves the gateway
        # speaks NAT-PMP before we ask it to open anything.
        external = _natpmp_request(sock, gateway, b"\x00\x00", 128)
        if external is None:
            return PortMapping(error="gateway does not speak NAT-PMP")
        external_ip = socket.inet_ntoa(external[8:12]) if len(external) >= 12 else ""
        response = _natpmp_request(
            sock, gateway, _natpmp_map_payload(opcode, port, lifetime), opcode + 128
        )
        if response is None:
            return PortMapping(error="port mapping was refused")
        mapped_port = struct.unpack("!H", response[10:12])[0] if len(response) >= 12 else port
        return PortMapping(
            ok=True,
            method="natpmp",
            internal_port=int(port),
            external_port=int(mapped_port or port),
            external_ip=external_ip,
            lifetime=int(lifetime),
            extra={"gateway": gateway},
        )


def natpmp_map(port: int, protocol: str = "TCP", lifetime: int = 3600, gateway: str = "") -> PortMapping:
    """Ask a NAT-PMP gateway to forward ``port``, trying each candidate."""
    candidates = [gateway] if gateway else gateway_candidates()
    if not candidates:
        return PortMapping(error="no gateway found")
    last = "no gateway answered"
    for candidate in candidates:
        try:
            result = _natpmp_map_one(candidate, port, protocol, lifetime)
        except Exception as exc:  # noqa: BLE001
            last = f"NAT-PMP failed: {exc}"
            continue
        if result.ok:
            return result
        last = result.error
    return PortMapping(error=last)


# ---------------------------------------------------------------------------
# UPnP IGD
# ---------------------------------------------------------------------------
def _ssdp_discover(timeout: float = 2.5) -> List[str]:
    """Return candidate device description URLs from SSDP responders."""
    locations: List[str] = []
    targets = ("urn:schemas-upnp-org:device:InternetGatewayDevice:1", "upnp:rootdevice")
    iface_ips: List[str] = [""]
    try:
        from finet.network import netif

        for ip in netif.advertised_ipv4(_local_ipv4()):
            if ip and ip not in iface_ips:
                iface_ips.append(ip)
    except Exception:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            sock.settimeout(timeout)
            for iface in iface_ips:
                if iface:
                    try:
                        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(iface))
                    except OSError:
                        continue
                for target in targets:
                    message = (
                        "M-SEARCH * HTTP/1.1\r\n"
                        f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
                        'MAN: "ssdp:discover"\r\n'
                        "MX: 2\r\n"
                        f"ST: {target}\r\n\r\n"
                    ).encode("ascii")
                    try:
                        sock.sendto(message, (SSDP_ADDR, SSDP_PORT))
                    except OSError:
                        continue
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    sock.settimeout(max(0.2, deadline - time.monotonic()))
                    data, _addr = sock.recvfrom(8192)
                except (socket.timeout, OSError):
                    break
                text = data.decode("utf-8", "replace")
                for line in text.splitlines():
                    if line.lower().startswith("location:"):
                        url = line.split(":", 1)[1].strip()
                        if url and url not in locations:
                            locations.append(url)
    except Exception as exc:  # noqa: BLE001
        logger.debug("SSDP discovery failed: %s", exc)
    return locations


def _http_get(url: str, timeout: float = 3.0) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "FiNet/1.2"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(_MAX_XML_BYTES).decode("utf-8", "replace")


def _find_control_url(base_url: str, xml_text: str) -> Tuple[str, str]:
    """Locate the WAN connection service's control URL inside an IGD document."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return "", ""
    # Strip the namespace so the walk below is prefix-agnostic.
    for element in root.iter():
        if "}" in element.tag:
            element.tag = element.tag.split("}", 1)[1]
    for service in root.iter("service"):
        service_type = (service.findtext("serviceType") or "").strip()
        for wanted in _IGD_SERVICES:
            if service_type.startswith(wanted.rsplit(":", 1)[0]) and service_type == wanted:
                control = (service.findtext("controlURL") or "").strip()
                if control:
                    return _absolute(base_url, control), service_type
    # Some routers nest the WAN service one level down under a device node.
    for device in root.iter("device"):
        for service in device.iter("service"):
            service_type = (service.findtext("serviceType") or "").strip()
            if "WANIPConnection" in service_type or "WANPPPConnection" in service_type:
                control = (service.findtext("controlURL") or "").strip()
                if control:
                    return _absolute(base_url, control), service_type
    return "", ""


def _absolute(base_url: str, path: str) -> str:
    if path.lower().startswith("http://") or path.lower().startswith("https://"):
        return path
    match = re.match(r"^(https?://[^/]+)", base_url)
    origin = match.group(1) if match else base_url
    if not path.startswith("/"):
        base_path = base_url[len(origin):]
        base_dir = base_path.rsplit("/", 1)[0]
        path = f"{base_dir}/{path}"
    return origin + path


_SOAP_TEMPLATE = """<?xml version="1.0"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
 <s:Body>
  <u:{action} xmlns:u="{service}">
{args}  </u:{action}>
 </s:Body>
</s:Envelope>
"""


def _soap_call(control_url: str, service: str, action: str, args: str, timeout: float = 4.0) -> str:
    body = _SOAP_TEMPLATE.format(action=action, service=service, args=args).encode("utf-8")
    request = urllib.request.Request(
        control_url,
        data=body,
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{service}#{action}"',
            "User-Agent": "FiNet/1.2",
            "Connection": "close",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(_MAX_XML_BYTES).decode("utf-8", "replace")


def upnp_map(port: int, protocol: str = "TCP", lifetime: int = 3600, local_ip: str = "") -> PortMapping:
    """Ask a UPnP gateway to forward ``port``."""
    local_ip = local_ip or _local_ipv4()
    if not local_ip:
        return PortMapping(error="no local address")
    locations = _ssdp_discover()
    if not locations:
        return PortMapping(error="no UPnP gateway answered SSDP")
    last_error = ""
    for location in locations:
        try:
            control_url, service = _find_control_url(location, _http_get(location))
            if not control_url:
                last_error = "gateway exposes no WAN connection service"
                continue
            external_ip = ""
            try:
                reply = _soap_call(
                    control_url,
                    service,
                    "GetExternalIPAddress",
                    "   <NewRemoteHost></NewRemoteHost>\n",
                )
                found = re.search(r"<NewExternalIPAddress>([^<]*)</NewExternalIPAddress>", reply)
                if found:
                    external_ip = found.group(1).strip()
            except Exception:  # noqa: BLE001 - optional information
                pass
            args = (
                "   <NewRemoteHost></NewRemoteHost>\n"
                f"   <NewExternalPort>{int(port)}</NewExternalPort>\n"
                f"   <NewProtocol>{protocol.upper()}</NewProtocol>\n"
                f"   <NewInternalPort>{int(port)}</NewInternalPort>\n"
                f"   <NewInternalClient>{local_ip}</NewInternalClient>\n"
                "   <NewEnabled>1</NewEnabled>\n"
                f"   <NewPortMappingDescription>{_DESCRIPTION}</NewPortMappingDescription>\n"
                f"   <NewLeaseDuration>{int(lifetime)}</NewLeaseDuration>\n"
            )
            _soap_call(control_url, service, "AddPortMapping", args)
            return PortMapping(
                ok=True,
                method="upnp",
                internal_port=int(port),
                external_port=int(port),
                external_ip=external_ip,
                lifetime=int(lifetime),
                extra={"control_url": control_url, "service": service, "local_ip": local_ip},
            )
        except Exception as exc:  # noqa: BLE001 - try the next responder
            last_error = str(exc) or exc.__class__.__name__
            logger.debug("UPnP mapping via %s failed: %s", location, exc)
    return PortMapping(error=f"UPnP failed: {last_error}" if last_error else "UPnP failed")


def upnp_unmap(port: int, protocol: str = "TCP", mapping: Optional[PortMapping] = None) -> bool:
    """Remove a previously created UPnP mapping, when it can be located again."""
    control_url = (mapping.extra.get("control_url") if mapping else "") or ""
    service = (mapping.extra.get("service") if mapping else "") or ""
    if not control_url or not service:
        return False
    try:
        args = (
            "   <NewRemoteHost></NewRemoteHost>\n"
            f"   <NewExternalPort>{int(port)}</NewExternalPort>\n"
            f"   <NewProtocol>{protocol.upper()}</NewProtocol>\n"
        )
        _soap_call(control_url, service, "DeletePortMapping", args)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("UPnP unmap failed: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Unified entry point
# ---------------------------------------------------------------------------
def open_port(port: int, protocol: str = "TCP", lifetime: int = 3600, prefer: str = "") -> PortMapping:
    """Try to make ``port`` reachable from the internet.

    ``prefer`` may name ``"upnp"`` or ``"natpmp"`` to try one protocol first;
    both are attempted before giving up.
    """
    if not port:
        return PortMapping(error="no port to map")
    order = ["upnp", "natpmp"]
    if prefer in order:
        order.remove(prefer)
        order.insert(0, prefer)
    errors: List[str] = []
    for method in order:
        result = upnp_map(port, protocol, lifetime) if method == "upnp" else natpmp_map(port, protocol, lifetime)
        if result.ok:
            result.extra["attempted"] = ",".join(order)
            logger.info("Port %s/%s mapped via %s (%s)", port, protocol, result.method, result.summary())
            return result
        errors.append(f"{method}: {result.error}")
    return PortMapping(error=" | ".join(errors) or "no port mapping available")


def close_port(port: int, protocol: str = "TCP", mapping: Optional[PortMapping] = None) -> None:
    """Best-effort teardown of a mapping created by :func:`open_port`."""
    if not mapping or not mapping.ok:
        return
    if mapping.method == "upnp":
        upnp_unmap(port, protocol, mapping)
    # NAT-PMP mappings are leased; requesting lifetime 0 releases them early.
    elif mapping.method == "natpmp":
        try:
            gateway = mapping.extra.get("gateway") or default_gateway()
            if gateway:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    opcode = 2 if protocol.upper() == "TCP" else 1
                    sock.sendto(_natpmp_map_payload(opcode, port, 0), (gateway, NATPMP_PORT))
        except Exception:  # noqa: BLE001
            pass


def describe() -> str:
    """One-line summary of what this machine's gateway supports."""
    candidates = gateway_candidates()
    if not candidates:
        return "no gateway detected"
    if _ssdp_discover(timeout=1.5):
        return f"UPnP available (gateway {candidates[0]})"
    return f"gateway {candidates[0]}; UPnP not detected"
