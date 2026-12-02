"""Keep every test run inside its own throwaway data folder and LAN port.

Import this before ``finet``: ``finet.core.config`` resolves its writable root
and its network defaults at import time.  Without the override a test wrote the
developer's real ``data/finet.db`` and ``users/``: handshakes across the test
mesh saved contacts, and those contacts then showed up in the real chat list as
"bob", "alice", "relaynode" — people the user never met.

The second half is the discovery port.  Every test node used to broadcast on
the production 9401, so a test running on the same machine appeared in a real
Fi.Net window as another LAN user for as long as the suite lasted.  A random
high port keeps the two worlds apart.

The frozen-path probe (``test_frozen_config.py --probe``) resolves the layout of
a simulated installation and must see the real environment, so it opts out.
"""
from __future__ import annotations

import atexit
import os
import random
import shutil
import sys
import tempfile

_enabled = "--probe" not in sys.argv
_created: str | None = None

if _enabled:
    if not os.environ.get("FINET_DATA_DIR", "").strip():
        _created = tempfile.mkdtemp(prefix="finet-test-")
        os.environ["FINET_DATA_DIR"] = _created
    if not os.environ.get("FINET_LAN_UDP_PORT", "").strip():
        os.environ["FINET_LAN_UDP_PORT"] = str(random.randint(49152, 65535))
    # Tests must never SSDP-search the real LAN for a router to port-map.
    os.environ.setdefault("FINET_NO_UPNP", "1")


@atexit.register
def _cleanup() -> None:
    if _created:
        shutil.rmtree(_created, ignore_errors=True)
