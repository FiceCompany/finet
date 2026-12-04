"""WebRTC signaling over the Fi.Net TCP mesh."""
from __future__ import annotations

import time
import uuid
from typing import Any, Dict, Optional


def make_signal(
    kind: str,
    call_id: str,
    sdp: str = "",
    candidate: Optional[Dict] = None,
    room_id: str = "",
) -> Dict[str, Any]:
    return {
        "action": kind,
        "protocol": "/finet/signaling/1.0.0",
        "payload": {
            "call_id": call_id or str(uuid.uuid4()),
            "sdp": sdp,
            "candidate": candidate,
            "room_id": room_id,
            "ts": time.time(),
        },
    }
