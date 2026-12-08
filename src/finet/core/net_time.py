"""Internet time for rules that must not trust the device clock.

Some limits (the four-hour Field cooldown) only make sense against real time:
moving the system clock or copying an account file must not reset them.  There
is no server of our own, so the time comes from public NTP servers over SNTP's
simple request/response exchange — no third-party package, no HTTP URL.

Only a rough value is needed, but it still has to be believable: one server
with a wrong clock must not decide the answer, so up to three are queried and
the median is used.  A successful offset is cached for ten minutes so opening
the Fields tab does not wait on the network every time.
"""
from __future__ import annotations

import socket
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable, Optional

NTP_PORT = 123
#: Public pools/hosts any platform can resolve.  Tried in order.
NTP_SERVERS = ("pool.ntp.org", "time.cloudflare.com", "time.google.com")
#: Seconds between the NTP epoch (1900) and the Unix epoch (1970).
NTP_EPOCH_OFFSET = 2_208_988_800
#: The rule being protected needs hours, not milliseconds.
CACHE_SECONDS = 10 * 60
#: An offline lookup fails fast for a while instead of stalling the UI again
#: on every click while the machine has no route to the NTP servers.
FAILURE_SECONDS = 60
#: Plausibility window: 2020-01-01 … 2100-01-01.  A server outside it is
#: unusable (and a device clock lying about the year must not be trusted).
_MIN_VALID = 1_577_836_800.0
_MAX_VALID = 4_102_444_800.0

_cached_offset: Optional[float] = None
_cached_at = 0.0
_cached_net_time: Optional[float] = None
_failed_at: Optional[float] = None


def parse_ntp_timestamp(data: bytes) -> Optional[float]:
    """Transmit timestamp of an SNTP reply in Unix seconds, or ``None``.

    Offset 40 is the transmit timestamp — the server's answer time, computed
    when the request arrived, so it excludes the reply's network delay.
    """
    if len(data) < 48:
        return None
    seconds, fraction = struct.unpack("!II", data[40:48])
    if seconds == 0:
        return None
    value = seconds - NTP_EPOCH_OFFSET + fraction / float(1 << 32)
    return value if _MIN_VALID <= value <= _MAX_VALID else None


def _query(server: str, timeout: float) -> Optional[float]:
    packet = b"\x1b" + b"\0" * 47  # client mode, version 3, no auth
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(packet, (server, NTP_PORT))
        data, _address = sock.recvfrom(64)
    return parse_ntp_timestamp(data)


def reset_cache() -> None:
    """Forget the cached offset (tests, or a deliberate re-check)."""
    global _cached_offset, _cached_at, _cached_net_time, _failed_at
    _cached_offset = None
    _cached_at = 0.0
    _cached_net_time = None
    _failed_at = None


def internet_time(
    *,
    timeout: float = 1.2,
    servers: Iterable[str] = NTP_SERVERS,
    query: Callable[[str, float], Optional[float]] = _query,
) -> Optional[float]:
    """Current Unix time from the internet, or ``None`` when unavailable.

    ``query`` is injectable so the checks can exercise the median and the cache
    without a network.  A cached offset is re-applied to the monotonic-ish
    local clock, so the returned value keeps advancing between queries.
    """
    global _cached_offset, _cached_at, _cached_net_time, _failed_at
    now = time.time()
    mono = time.monotonic()
    if _cached_net_time is not None and 0 <= mono - _cached_at < CACHE_SECONDS:
        return _cached_net_time + (mono - _cached_at)
    if _failed_at is not None and 0 <= mono - _failed_at < FAILURE_SECONDS:
        return None

    def attempt(server: str) -> Optional[float]:
        try:
            return query(server, timeout)
        except Exception:
            return None

    # Every server is asked at the same time: three sequential 1.2 s timeouts
    # would freeze the tab for nearly four seconds on a machine with no route.
    servers = tuple(servers)
    with ThreadPoolExecutor(max_workers=max(1, min(len(servers), 3))) as pool:
        answers = list(pool.map(attempt, servers))
    samples = [
        value for value in answers
        if value is not None and _MIN_VALID <= value <= _MAX_VALID
    ]
    if not samples:
        _failed_at = mono
        return None
    samples.sort()
    value = samples[len(samples) // 2]
    _cached_offset = value - now
    _cached_net_time = value
    _cached_at = mono
    _failed_at = None
    return value
