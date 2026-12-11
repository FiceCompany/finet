"""Minimal RFC 5389 STUN Binding discovery.

This module intentionally has no third-party dependency. It discovers the
public UDP mapped address/port through standard STUN servers. The result is
used by Fi.Net to advertise realistic public reachability metadata and to give
peers enough information for NAT-aware connection attempts.
"""
from __future__ import annotations

import os
import secrets
import socket
import struct
import sys
import time
from typing import Any, Iterable, Optional

MAGIC_COOKIE = 0x2112A442
BINDING_REQUEST = 0x0001
BINDING_RESPONSE = 0x0101
ATTR_MAPPED_ADDRESS = 0x0001
ATTR_XOR_MAPPED_ADDRESS = 0x0020
DEFAULT_STUN_SERVERS = (
    "stun.l.google.com:19302",
    "stun1.l.google.com:19302",
    "stun.cloudflare.com:3478",
)


def _server_from_url(url: str) -> tuple[str, int]:
    raw = (url or "").strip()
    if raw.startswith("stun:"):
        raw = raw[5:]
    if raw.startswith("//"):
        raw = raw[2:]
    raw = raw.split("/", 1)[0]
    if raw.startswith("[") and "]:" in raw:
        host, port_s = raw[1:].rsplit("]:", 1)
        return host, int(port_s)
    if raw.count(":") == 1:
        host, port_s = raw.rsplit(":", 1)
        return host, int(port_s)
    return raw, 3478


def _pad4(length: int) -> int:
    return (4 - (length % 4)) % 4


def _parse_mapped_address(value: bytes, transaction_id: bytes, xor: bool) -> Optional[tuple[str, int]]:
    if len(value) < 4:
        return None
    family = value[1]
    port = struct.unpack("!H", value[2:4])[0]
    if xor:
        port ^= MAGIC_COOKIE >> 16
    if family == 0x01 and len(value) >= 8:
        raw = value[4:8]
        if xor:
            mask = struct.pack("!I", MAGIC_COOKIE)
            raw = bytes(a ^ b for a, b in zip(raw, mask))
        return socket.inet_ntop(socket.AF_INET, raw), port
    if family == 0x02 and len(value) >= 20:
        raw = value[4:20]
        if xor:
            mask = struct.pack("!I", MAGIC_COOKIE) + transaction_id
            raw = bytes(a ^ b for a, b in zip(raw, mask))
        return socket.inet_ntop(socket.AF_INET6, raw), port
    return None


def _parse_response(data: bytes, transaction_id: bytes) -> Optional[tuple[str, int]]:
    if len(data) < 20:
        return None
    msg_type, length, cookie = struct.unpack("!HHI", data[:8])
    if msg_type != BINDING_RESPONSE or cookie != MAGIC_COOKIE or data[8:20] != transaction_id:
        return None
    end = min(len(data), 20 + length)
    pos = 20
    mapped = None
    while pos + 4 <= end:
        attr_type, attr_len = struct.unpack("!HH", data[pos : pos + 4])
        pos += 4
        value = data[pos : pos + attr_len]
        pos += attr_len + _pad4(attr_len)
        if attr_type == ATTR_XOR_MAPPED_ADDRESS:
            parsed = _parse_mapped_address(value, transaction_id, xor=True)
            if parsed:
                return parsed
        if attr_type == ATTR_MAPPED_ADDRESS:
            mapped = _parse_mapped_address(value, transaction_id, xor=False)
    return mapped


def discover_mapped_address(
    servers: Iterable[str] = DEFAULT_STUN_SERVERS,
    timeout: float = 1.8,
    local_port: int = 0,
) -> Optional[dict[str, Any]]:
    """Return public UDP mapping as dict or None.

    Example:
        {"address": "203.0.113.10", "port": 51234, "server": "stun..."}
    """
    transaction_id = secrets.token_bytes(12)
    packet = struct.pack("!HHI12s", BINDING_REQUEST, 0, MAGIC_COOKIE, transaction_id)
    for server in servers:
        try:
            host, port = _server_from_url(server)
            infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_DGRAM)
        except Exception:
            continue
        for family, socktype, proto, _canon, sockaddr in infos:
            sock = None
            try:
                sock = socket.socket(family, socktype, proto)
                if sys.platform == "win32" and hasattr(socket, "SIO_UDP_CONNRESET"):
                    try:
                        sock.ioctl(socket.SIO_UDP_CONNRESET, False)
                    except OSError:
                        pass
                sock.settimeout(timeout)
                if local_port:
                    bind_host = "::" if family == socket.AF_INET6 else "0.0.0.0"
                    try:
                        sock.bind((bind_host, local_port))
                    except OSError:
                        pass
                started = time.time()
                sock.sendto(packet, sockaddr)
                data, _ = sock.recvfrom(2048)
                parsed = _parse_response(data, transaction_id)
                if parsed:
                    address, mapped_port = parsed
                    return {
                        "address": address,
                        "port": mapped_port,
                        "local_port": local_port,
                        "server": f"{host}:{port}",
                        "family": "ipv6" if family == socket.AF_INET6 else "ipv4",
                        "rtt_ms": int((time.time() - started) * 1000),
                    }
            except Exception:
                pass
            finally:
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass
    return None


def stun_servers_from_env(defaults: Iterable[dict[str, str] | str]) -> list[str]:
    env = os.environ.get("FINET_STUN", "").strip()
    if env:
        return [item.strip() for item in env.replace(";", ",").split(",") if item.strip()]
    out: list[str] = []
    for item in defaults:
        if isinstance(item, dict):
            urls = item.get("urls", "")
            if isinstance(urls, str):
                out.append(urls)
        elif item:
            out.append(str(item))
    return out or list(DEFAULT_STUN_SERVERS)
