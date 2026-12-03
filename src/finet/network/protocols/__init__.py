"""Protocol helpers — JSON line framing over asyncio streams."""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from finet.core.config import MAX_PACKET_BYTES


#: Largest line a peer may send before it has completed the handshake.  The
#: hello carries the profile pictures and a DHT dump, so it is generous, but
#: it is nowhere near MAX_PACKET_BYTES: an unauthenticated socket must not be
#: able to make us buffer tens of megabytes.
HELLO_MAX_BYTES = 8 * 1024 * 1024


def lift_read_limit(reader) -> None:
    """Raise a stream's line limit to ``MAX_PACKET_BYTES`` once the peer is admitted.

    Sockets are opened with the small ``HELLO_MAX_BYTES`` limit; only an
    authenticated connection may send full-size packets.
    """
    try:
        reader._limit = MAX_PACKET_BYTES
    except AttributeError:
        pass


class PacketTooLarge(ValueError):
    """The packet cannot be framed: it exceeds ``MAX_PACKET_BYTES``.

    Distinct from an I/O failure on purpose — the connection it was meant for
    is perfectly healthy, so it must not be closed over one bad packet.
    """


def encode_packet(packet: Dict[str, Any]) -> bytes:
    data = (json.dumps(packet, ensure_ascii=False) + "\n").encode("utf-8")
    if len(data) > MAX_PACKET_BYTES:
        raise PacketTooLarge(f"packet of {len(data)} bytes exceeds MAX_PACKET_BYTES")
    return data


async def write_packet(writer, packet: Dict[str, Any]) -> None:
    writer.write(encode_packet(packet))
    await writer.drain()


async def read_packet(reader, timeout: Optional[float] = None) -> Optional[Dict[str, Any]]:
    import asyncio

    try:
        if timeout:
            line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        else:
            line = await reader.readline()
    except Exception:
        return None
    if not line:
        return None
    if len(line) > MAX_PACKET_BYTES:
        return None
    try:
        packet = json.loads(line.decode("utf-8"))
        if not isinstance(packet, dict):
            return None
        if not isinstance(packet.get("payload", {}), dict):
            return None
        if not isinstance(packet.get("action", ""), str) or not isinstance(packet.get("protocol", ""), str):
            return None
        return packet
    except Exception:
        return None
